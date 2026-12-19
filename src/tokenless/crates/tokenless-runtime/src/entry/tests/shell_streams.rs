use super::*;

fn pair(stdout: &str, stderr: &str) -> PostToolRequest {
    let mut req = post_tool_request(stdout);
    req.result_kind = ResultKind::ShellStreams;
    req.stderr = Some(stderr.into());
    req.capabilities.recovery = RecoveryMethod::Shell;
    req
}

fn report() -> String {
    serde_json::to_string_pretty(
        &(0..50)
            .map(|i| json!({"id":i,"label":"record","active":true}))
            .collect::<Vec<_>>(),
    )
    .unwrap()
}

#[test]
fn independent_detection_one_measurement_and_visible_keys() {
    let store: Arc<dyn StashStore> = Arc::new(InMemoryStore::new());
    let req = pair(&report(), &failing_build_log());
    let result = post_tool_with_store(&req, &options(), Some(&store)).unwrap();
    let r = result.response;
    assert!(r.is_applied());
    assert_ne!(r.output, req.content);
    assert_ne!(r.stderr, req.stderr);
    assert_eq!(
        result.stats.input,
        format!("{}{}", report(), failing_build_log())
    );
    assert_eq!(
        result.stats.measured_output,
        format!("{}{}", r.output, r.stderr.as_ref().unwrap())
    );
    assert!(r.after_tokens < r.before_tokens);
    assert!(!r.stash_keys.is_empty());
    assert_eq!(store.len(), r.stash_keys.len());
    for key in &r.stash_keys {
        assert!(result.stats.measured_output.contains(key));
        assert!(store.retrieve(key).unwrap().is_some());
    }
}

#[test]
fn either_or_neither_stream_can_change_and_legacy_stderr_is_ignored() {
    let opaque = "保留\r\n".repeat(1800);
    for other in ["", &opaque] {
        for reverse in [true, false] {
            let json = report();
            let req = if reverse {
                pair(other, &json)
            } else {
                pair(&json, other)
            };
            let r = post_tool_with_store(&req, &options(), None)
                .unwrap()
                .response;
            assert!(r.is_applied());
            assert_eq!(r.output == req.content, reverse);
            assert_eq!(r.stderr == req.stderr, !reverse);
        }
    }
    let mut req = pair("ok", &opaque);
    let unchanged = post_tool_with_store(&req, &options(), None)
        .unwrap()
        .response;
    assert!(!unchanged.is_applied());
    assert_eq!(unchanged.stderr, req.stderr);
    req.result_kind = ResultKind::Tool;
    req.stderr = Some(report());
    let legacy = post_tool_with_store(&req, &options(), None).unwrap();
    assert_eq!(legacy.stats.input, "ok");
    assert!(
        serde_json::to_value(legacy.response)
            .unwrap()
            .get("stderr")
            .is_none()
    );
}

#[test]
fn whole_result_bypasses_and_dry_run_never_publish() {
    let req = pair(&report(), &failing_build_log());
    let store: Arc<dyn StashStore> = Arc::new(InMemoryStore::new());
    let unchanged = |req: &PostToolRequest, opts: &EntryOptions| {
        let r = post_tool_with_store(req, opts, Some(&store))
            .unwrap()
            .response;
        assert_eq!(r.output, req.content);
        assert_eq!(r.stderr, req.stderr);
        assert!(r.stash_keys.is_empty());
        assert!(r.applied_operations.is_empty());
        assert_eq!(store.len(), 0);
        r.disposition
    };
    let mut opts = options();
    opts.compression_enabled = false;
    assert_eq!(unchanged(&req, &opts), Disposition::DryRun);
    for code in [None, Some(-1), Some(126), Some(127), Some(137)] {
        let mut error = req.clone();
        error.status = ToolResultStatus::Error;
        error.exit_code = code;
        assert_eq!(unchanged(&error, &options()), Disposition::ToolError);
    }
    for status in [ToolResultStatus::Denied, ToolResultStatus::Interrupted] {
        unchanged(
            &PostToolRequest {
                status,
                ..req.clone()
            },
            &options(),
        );
    }
    let mut routed = req.clone();
    routed.output_optimization = OutputOptimization::Rtk;
    unchanged(&routed, &options());
    routed = req.clone();
    routed.command = Some("tokenless retrieve abc12345".into());
    unchanged(&routed, &options());
    routed = req;
    routed.command = Some("cargo test".into());
    opts.compression_enabled = true;
    opts.exclude_commands = vec!["cargo".into()];
    unchanged(&routed, &opts);
}

#[test]
fn failed_second_publication_rolls_back_the_first_and_shared_keys_are_unique() {
    let log = failing_build_log();
    let store: Arc<dyn StashStore> = Arc::new(FailAfterFirstStore {
        inner: InMemoryStore::new(),
        stashes: AtomicUsize::new(0),
    });
    let req = pair(&log, &log.replace("package-", "second-"));
    assert!(matches!(
        post_tool_with_store(&req, &options(), Some(&store)),
        Err(RuntimeError::StashWrite { count: 1 })
    ));
    assert_eq!(store.len(), 0);
    let store: Arc<dyn StashStore> = Arc::new(InMemoryStore::new());
    let result = post_tool_with_store(&pair(&log, &log), &options(), Some(&store)).unwrap();
    assert!(result.response.is_applied());
    assert_eq!(result.response.stash_keys.len(), 1);
    assert_eq!(result.stash_writes, Some(1));
    assert_eq!(store.len(), 1);
}

#[test]
fn shell_budget_counts_encoded_bytes_before_publishing() {
    let log = failing_build_log();
    let mut req = pair("status: \"🧩\"\r\n", &log);
    let run = |req: &PostToolRequest| {
        let store: Arc<dyn StashStore> = Arc::new(InMemoryStore::new());
        let outcome = post_tool_with_store(req, &options(), Some(&store)).unwrap();
        (outcome, store.len())
    };
    let (baseline, rows) = run(&req);
    assert!(baseline.response.is_applied());
    assert!(rows > 0);
    let size = serde_json::to_vec(&baseline.response).unwrap().len();

    req.max_result_bytes = Some(size - 1);
    let (declined, rows) = run(&req);
    assert_eq!(rows, 0);
    assert_eq!(declined.response.disposition, Disposition::Passthrough);
    assert_eq!(declined.response.output, req.content);
    assert_eq!(declined.response.stderr, req.stderr);
    assert!(declined.response.stash_keys.is_empty());
    assert_eq!(declined.stats.input, declined.stats.measured_output);

    req.max_result_bytes = Some(size);
    let (accepted, rows) = run(&req);
    assert_eq!(accepted.response, baseline.response);
    assert_eq!(rows, baseline.response.stash_keys.len());
}
