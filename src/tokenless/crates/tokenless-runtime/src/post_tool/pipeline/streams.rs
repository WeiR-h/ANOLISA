//! Arbitrate a host-delimited pair as a single PostTool outcome.

use super::{
    Arc, BYTE_ESTIMATOR_ID, ContentOrigin, ContentType, Disposition, InMemoryStore, Instant,
    PostToolPipeline, PostToolPipelineConfig, PostToolRequest, PostToolRun, Recoverability,
    StashLedger, StashStore, ToolResultStatus, estimate_tokens, estimate_tokens_from_bytes,
    is_hard_execution_exit, passthrough,
};
use tokenless_protocol::ResultKind;

impl PostToolPipeline {
    pub(crate) fn run_streams(
        request: &PostToolRequest,
        config: &PostToolPipelineConfig,
        store: Option<&Arc<dyn StashStore>>,
        before_tokens: u64,
    ) -> PostToolRun {
        let started = Instant::now();
        let mut pair = passthrough(request, before_tokens, ContentType::Unknown);
        pair.response.content_type = None;
        let Some(stderr) = &request.stderr else {
            return pair;
        };
        let bytes = request.content.len() + stderr.len();
        if bytes > config.max_input_bytes {
            let tokens = estimate_tokens_from_bytes(bytes) as u64;
            pair.response.before_tokens = tokens;
            pair.response.after_tokens = tokens;
            pair.response.tokenizer_id = BYTE_ESTIMATOR_ID.to_owned();
            return pair;
        }
        if !matches!(
            request.content_origin,
            ContentOrigin::CommandOutput | ContentOrigin::FileRead
        ) || !request.capabilities.replace_output
            || !request.capabilities.replace_with_text
            || request.exit_code.is_some_and(is_hard_execution_exit)
            || (request.status == ToolResultStatus::Error && request.exit_code.is_none())
        {
            return pair;
        }

        // Neither stream may publish a marker before the other has passed
        // arbitration. Reuse the same domain policies and error fact guard.
        let stage = store
            .filter(|_| config.stash_enabled)
            .map(|_| Arc::new(InMemoryStore::new()) as Arc<dyn StashStore>);
        let mut single = PostToolRequest {
            result_kind: ResultKind::Tool,
            stderr: None,
            ..request.clone()
        };
        let stdout_run = Self::run(&single, config, stage.as_ref());
        single.content.clone_from(stderr);
        let stderr_run = Self::run(&single, config, stage.as_ref());
        let runs = [&stdout_run, &stderr_run];
        pair.fact_guard_violation = stdout_run
            .fact_guard_violation
            .or(stderr_run.fact_guard_violation);
        if started.elapsed() > config.timeout
            || runs
                .iter()
                .any(|r| r.response.disposition == Disposition::Timeout)
        {
            pair.response.disposition = Disposition::Timeout;
            return pair;
        }
        let errors = runs.iter().filter_map(|r| r.stash_errors).sum::<usize>();
        if errors != 0 {
            pair.stash_errors = Some(errors);
            return pair;
        }
        let stdout = selected(&stdout_run, &request.content);
        let err = selected(&stderr_run, stderr);
        if stdout.is_none() && err.is_none() {
            return pair;
        }
        let candidate = [stdout.unwrap_or(&request.content), err.unwrap_or(stderr)].concat();
        let after = estimate_tokens(&candidate) as u64;
        // A host may need to restore a newline before the next section
        // or status line. Budget those bytes before publishing any keys.
        let breaks = [(stdout, &request.content), (err, stderr)]
            .iter()
            .filter(|(out, raw)| {
                raw.ends_with('\n') && out.is_some_and(|text| !text.ends_with('\n'))
            })
            .count();
        if after >= before_tokens || candidate.len() + breaks >= bytes {
            pair.response.disposition = Disposition::NoSavings;
            return pair;
        }
        let mut keys = Vec::new();
        for (run, output) in [(&stdout_run, stdout), (&stderr_run, err)] {
            if output.is_none() {
                continue;
            }
            pair.operations.extend_from_slice(&run.operations);
            for key in &run.response.stash_keys {
                if !keys.contains(key) {
                    keys.push(key.clone());
                }
            }
        }
        pair.response.after_tokens = after;
        if config.compression_enabled {
            if !keys.is_empty() {
                pair.response.recoverability = Recoverability::Retrievable;
            }
            pair.response.stash_keys = keys;
            pair.response.disposition = Disposition::Applied;
            pair.response
                .applied_operations
                .clone_from(&pair.operations);
            if let Some(output) = stdout {
                pair.response.output = output.to_owned();
            }
            if let Some(output) = err {
                pair.response.stderr = Some(output.to_owned());
            }
            // The host reads a JSON object, including escaped text and
            // recovery keys. Do not publish data for a response it cannot read.
            if let Some(limit) = request.max_result_bytes
                && (candidate.len() >= limit
                    || !serde_json::to_vec(&pair.response).is_ok_and(|json| json.len() <= limit))
            {
                let mut unchanged = passthrough(request, before_tokens, ContentType::Unknown);
                unchanged.response.content_type = None;
                return unchanged;
            }
            if let (Some(stage), Some(target)) = (stage, store) {
                let mut ledger = StashLedger::default();
                if !publish(
                    &pair.response.stash_keys,
                    stage.as_ref(),
                    target.as_ref(),
                    &mut ledger,
                ) {
                    ledger.rollback(Some(target.as_ref()));
                    pair.stash_errors = Some(1 + ledger.errors());
                    return pair;
                }
                pair.stash_errors = Some(0);
                pair.stash_writes = Some(ledger.live_writes());
                pair.stash_size = Some(target.len());
            }
        } else {
            pair.response.disposition = Disposition::DryRun;
        }
        pair.candidate = Some(candidate);
        pair
    }
}

fn selected<'a>(run: &'a PostToolRun, original: &str) -> Option<&'a str> {
    let text = run.candidate.as_deref()?;
    (matches!(
        run.response.disposition,
        Disposition::Applied | Disposition::DryRun
    ) && !text.is_empty()
        && text.len() <= original.len()
        && run.response.recoverability != Recoverability::Unrecoverable)
        .then_some(text)
}

// An insertion can evict an earlier row in a bounded store. Verify the
// whole set after the last write, including keys shared by both streams.
fn publish(
    keys: &[String],
    staged: &dyn StashStore,
    target: &dyn StashStore,
    ledger: &mut StashLedger,
) -> bool {
    for key in keys {
        let Ok(Some(payload)) = staged.retrieve(key) else {
            return false;
        };
        let Ok(write) = target.stash(&payload) else {
            return false;
        };
        let matches = write.key == *key;
        ledger.record(write);
        if !matches {
            return false;
        }
    }
    keys.iter()
        .all(|key| matches!(target.retrieve(key), Ok(Some(_))))
}
