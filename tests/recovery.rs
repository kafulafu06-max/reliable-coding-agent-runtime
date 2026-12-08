use reliable_coding_agent_runtime::{ExecutionRecord, LlmCallRecord, TaskStore};
use rusqlite::Connection;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};

struct Database(PathBuf);

impl Database {
    fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        Self(std::env::temp_dir().join(format!(
            "runtime-recovery-{}-{}-{}.sqlite",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        )))
    }

    fn open(&self) -> TaskStore {
        TaskStore::open(self.0.to_str().unwrap()).unwrap()
    }

    fn statuses(&self, job_id: i64, run_id: i64, step_id: i64) -> (String, String, String) {
        Connection::open(&self.0)
            .unwrap()
            .query_row(
                "SELECT jobs.status, runs.status, steps.status
                 FROM jobs JOIN runs ON runs.job_id = jobs.id JOIN steps ON steps.run_id = runs.id
                 WHERE jobs.id = ?1 AND runs.id = ?2 AND steps.id = ?3",
                (job_id, run_id, step_id),
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .unwrap()
    }
}

impl Drop for Database {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn interrupted_job(db: &Database) -> (i64, i64, i64) {
    let mut store = db.open();
    let job = store.create_job("interrupted").unwrap();
    let (run, step) = store.begin_run(job).unwrap();
    (job, run, step)
}

#[test]
fn reopening_reconciles_running_rows_without_execution() {
    let db = Database::new();
    let (job, run, step) = interrupted_job(&db);
    let mut store = db.open();
    assert_eq!(store.reconcile_interrupted_runs().unwrap(), vec![run]);
    let (job_status, run_status, step_status) = db.statuses(job, run, step);
    assert_eq!([job_status, run_status, step_status], ["Uncertain"; 3]);
    let events = store.list_job_events(job).unwrap();
    assert_eq!(
        events
            .iter()
            .map(|event| event.kind.as_str())
            .collect::<Vec<_>>(),
        [
            "JobCreated",
            "JobStarted",
            "RunStarted",
            "StepStarted",
            "RunReconciledUncertain"
        ]
    );
    assert!(store.list_execution_records(None).unwrap().is_empty());
}

#[test]
fn reconciliation_is_idempotent() {
    let db = Database::new();
    let (job, _, _) = interrupted_job(&db);
    let mut store = db.open();
    store.reconcile_interrupted_runs().unwrap();
    let events = store.list_job_events(job).unwrap();
    assert!(store.reconcile_interrupted_runs().unwrap().is_empty());
    assert_eq!(store.list_job_events(job).unwrap(), events);
}

#[test]
fn rerun_after_reconciliation_keeps_order_and_rejects_stale_finish() {
    let db = Database::new();
    let (job, old_run, old_step) = interrupted_job(&db);
    let mut store = db.open();
    store.reconcile_interrupted_runs().unwrap();
    let (run, step) = store.begin_run(job).unwrap();
    assert_ne!((run, step), (old_run, old_step));
    assert!(store.finish_run(job, old_run, old_step, false).is_err());
    store.finish_run(job, run, step, true).unwrap();
    let (job_status, run_status, step_status) = db.statuses(job, run, step);
    assert_eq!([job_status, run_status, step_status], ["Succeeded"; 3]);
    let events = store.list_job_events(job).unwrap();
    assert_eq!(
        events
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        (1..=11).collect::<Vec<_>>()
    );
    assert_eq!(events.last().unwrap().kind, "JobSucceeded");
}

#[test]
fn evidence_round_trips_and_legacy_executions_stay_unlinked() {
    let db = Database::new();
    Connection::open(&db.0)
        .unwrap()
        .execute_batch(
            "CREATE TABLE execution_records (
                id INTEGER PRIMARY KEY, command TEXT NOT NULL, working_directory TEXT NOT NULL,
                exit_code INTEGER NOT NULL, stdout_summary TEXT NOT NULL,
                stderr_summary TEXT NOT NULL, timed_out INTEGER NOT NULL
            );
            INSERT INTO execution_records VALUES (1, 'legacy', '.', 0, '', '', 0);",
        )
        .unwrap();
    let mut store = db.open();
    let job = store.create_job("quote \" and newline\n").unwrap();
    let (run, step) = store.begin_run(job).unwrap();
    let execution = ExecutionRecord {
        run_id: Some(run),
        step_id: Some(step),
        command: "test".into(),
        working_directory: ".".into(),
        exit_code: -9,
        stdout_summary: "line\n\t\u{0}".into(),
        stderr_summary: String::new(),
        timed_out: true,
    };
    let call = LlmCallRecord {
        run_id: Some(run),
        step_id: Some(step),
        provider: "test-provider".into(),
        model: "test-model".into(),
        prompt_tokens: 12,
        completion_tokens: 3,
        total_tokens: 15,
        ttft_ms: 4,
        latency_ms: 9,
        estimated_cost_usd: 0.00004,
        retry_count: 1,
        fallback_used: true,
        status: "succeeded".into(),
        error_kind: String::new(),
    };
    assert!(store.record_llm_call(&call).unwrap() > 0);
    store.record_execution(&execution).unwrap();
    drop(store);
    let store = db.open();
    assert_eq!(store.list_execution_records(None).unwrap()[0].run_id, None);
    assert_eq!(store.list_llm_calls(Some(run)).unwrap(), vec![call]);
    assert_eq!(
        store.list_execution_records(Some(run)).unwrap(),
        vec![execution]
    );
    assert!(store.list_llm_calls(Some(run + 1)).unwrap().is_empty());
    let trace = store.job_trace_json(job).unwrap();
    assert!(trace.contains(r#""title":"quote \" and newline\n""#));
    assert!(trace.contains(r#""stdout_summary":"line\n\t\u0000""#));
    assert!(trace.contains(r#""model":"test-model""#));
    assert!(!trace.contains("legacy"));
}
