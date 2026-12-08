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

fn live_pid() -> i64 {
    i64::from(std::process::id())
}

#[cfg(unix)]
fn dead_pid() -> i64 {
    let mut child = std::process::Command::new("true").spawn().unwrap();
    let pid = i64::from(child.id());
    assert!(child.wait().unwrap().success());
    assert!(!reliable_coding_agent_runtime::is_process_alive(pid));
    pid
}

#[test]
fn live_lease_is_skipped_and_fences_finish_and_heartbeat() {
    let db = Database::new();
    let mut store = db.open();
    let job = store.create_job("active").unwrap();
    assert!(store.begin_run_with_lease(job, 0, 30_000, None).is_err());
    assert!(
        store
            .begin_run_with_lease(job, live_pid(), 0, None)
            .is_err()
    );
    assert!(
        store
            .begin_run_with_lease(job, live_pid(), 30_000, Some(""))
            .is_err()
    );
    let lease = store
        .begin_run_with_lease(job, live_pid(), 30_000, None)
        .unwrap();
    assert!(
        store
            .begin_run_with_lease(job, live_pid(), 30_000, None)
            .is_err()
    );
    let trace = store.job_trace_json(job).unwrap();
    assert!(store.reconcile_interrupted_runs().unwrap().is_empty());
    assert_eq!(store.job_trace_json(job).unwrap(), trace);
    assert!(store.renew_lease(lease.run_id, "wrong", 60_000).is_err());
    assert!(
        store
            .finish_run(job, lease.run_id, lease.step_id, true)
            .is_err()
    );
    assert!(
        store
            .finish_run_with_lease(job, lease.run_id, lease.step_id, Some("wrong"), true)
            .is_err()
    );
    assert!(
        store
            .renew_lease(lease.run_id, &lease.lease_id, 60_000)
            .unwrap()
            > lease.lease_expires_at
    );
    store
        .finish_run_with_lease(
            job,
            lease.run_id,
            lease.step_id,
            Some(&lease.lease_id),
            true,
        )
        .unwrap();
    let (job_status, run_status, step_status) = db.statuses(job, lease.run_id, lease.step_id);
    assert_eq!([job_status, run_status, step_status], ["Succeeded"; 3]);

    let forced_job = store.create_job("force").unwrap();
    let forced = store
        .begin_run_with_lease(forced_job, live_pid(), 30_000, None)
        .unwrap();
    assert_eq!(
        store.reconcile_stale_runs(None, true).unwrap(),
        vec![forced.run_id]
    );
    let (job_status, run_status, step_status) =
        db.statuses(forced_job, forced.run_id, forced.step_id);
    assert_eq!([job_status, run_status, step_status], ["Uncertain"; 3]);
}

#[test]
fn expired_lease_is_reconciled_and_cannot_interfere_with_rerun() {
    let db = Database::new();
    let mut store = db.open();
    let job = store.create_job("expires").unwrap();
    let old = store
        .begin_run_with_lease(job, live_pid(), 1_000, None)
        .unwrap();
    let active_job = store.create_job("stays running").unwrap();
    let active = store
        .begin_run_with_lease(active_job, live_pid(), 60_000, None)
        .unwrap();
    assert_eq!(
        store
            .reconcile_stale_runs(Some(old.lease_expires_at + 1), false)
            .unwrap(),
        vec![old.run_id]
    );
    let (job_status, run_status, step_status) = db.statuses(job, old.run_id, old.step_id);
    assert_eq!([job_status, run_status, step_status], ["Uncertain"; 3]);
    assert_eq!(
        db.statuses(active_job, active.run_id, active.step_id).1,
        "Running"
    );
    assert!(
        store
            .renew_lease(old.run_id, &old.lease_id, 60_000)
            .is_err()
    );

    let new = store
        .begin_run_with_lease(job, live_pid(), 60_000, None)
        .unwrap();
    assert_ne!(new.lease_id, old.lease_id);
    assert!(
        store
            .finish_run_with_lease(job, old.run_id, old.step_id, Some(&old.lease_id), false)
            .is_err()
    );
    assert!(
        store
            .finish_run_with_lease(job, new.run_id, new.step_id, Some(&old.lease_id), false)
            .is_err()
    );
    store
        .finish_run_with_lease(job, new.run_id, new.step_id, Some(&new.lease_id), true)
        .unwrap();
    let events = store.list_job_events(job).unwrap();
    assert_eq!(
        events
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        (1..=11).collect::<Vec<_>>()
    );
    assert_eq!(events.last().unwrap().kind, "JobSucceeded");
    assert_eq!(db.statuses(job, new.run_id, new.step_id).1, "Succeeded");
}

#[cfg(unix)]
#[test]
fn dead_pid_is_reconciled_before_its_lease_expires_without_replay() {
    let db = Database::new();
    let mut store = db.open();
    let job = store.create_job("dead worker").unwrap();
    let lease = store
        .begin_run_with_lease(job, dead_pid(), 60_000, None)
        .unwrap();
    assert_eq!(
        store
            .reconcile_stale_runs(Some(lease.heartbeat_at), false)
            .unwrap(),
        vec![lease.run_id]
    );
    let (job_status, run_status, step_status) = db.statuses(job, lease.run_id, lease.step_id);
    assert_eq!([job_status, run_status, step_status], ["Uncertain"; 3]);
    assert!(store.list_execution_records(None).unwrap().is_empty());
}

#[test]
fn concurrent_wal_workers_reconcile_only_the_expired_lease() {
    let db = Database::new();
    let mut setup = db.open();
    let active_job = setup.create_job("active worker").unwrap();
    let stale_job = setup.create_job("stalled worker").unwrap();
    drop(setup);
    let active_run = std::thread::scope(|scope| {
        let (active_ready, wait_for_active) = std::sync::mpsc::channel();
        let (stale_ready, wait_for_stale) = std::sync::mpsc::channel();
        let (reconcile_done, wait_for_reconcile) = std::sync::mpsc::channel();
        let db_ref = &db;
        let worker = scope.spawn(move || {
            let mut store = db_ref.open();
            let lease = store
                .begin_run_with_lease(active_job, live_pid(), 60_000, None)
                .unwrap();
            active_ready.send(()).unwrap();
            wait_for_stale.recv().unwrap();
            for _ in 0..20 {
                store
                    .renew_lease(lease.run_id, &lease.lease_id, 60_000)
                    .unwrap();
            }
            wait_for_reconcile.recv().unwrap();
            store
                .finish_run_with_lease(
                    active_job,
                    lease.run_id,
                    lease.step_id,
                    Some(&lease.lease_id),
                    true,
                )
                .unwrap();
            lease
        });
        let mut store = db.open();
        let stale = store
            .begin_run_with_lease(stale_job, live_pid(), 1, None)
            .unwrap();
        wait_for_active.recv().unwrap();
        stale_ready.send(()).unwrap();
        let result = store.reconcile_stale_runs(Some(stale.lease_expires_at), false);
        reconcile_done.send(()).unwrap();
        assert_eq!(result.unwrap(), vec![stale.run_id]);
        assert_eq!(
            db.statuses(stale_job, stale.run_id, stale.step_id).1,
            "Uncertain"
        );
        assert!(store.list_execution_records(None).unwrap().is_empty());
        worker.join().unwrap()
    });
    assert_eq!(
        db.statuses(active_job, active_run.run_id, active_run.step_id)
            .1,
        "Succeeded"
    );
    let connection = Connection::open(&db.0).unwrap();
    let mode: String = connection
        .query_row("PRAGMA journal_mode", [], |row| row.get(0))
        .unwrap();
    assert_eq!(mode, "wal");
}

#[test]
fn legacy_run_schema_migrates_and_rejects_a_token_for_an_unleased_run() {
    let db = Database::new();
    Connection::open(&db.0)
        .unwrap()
        .execute_batch("CREATE TABLE runs (id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, status TEXT NOT NULL)")
        .unwrap();
    let mut store = db.open();
    let job = store.create_job("legacy").unwrap();
    let (run, step) = store.begin_run(job).unwrap();
    let trace = store.job_trace_json(job).unwrap();
    for field in ["worker_pid", "lease_id", "heartbeat_at", "lease_expires_at"] {
        assert!(trace.contains(&format!("\"{field}\":null")));
    }
    assert!(
        store
            .finish_run_with_lease(job, run, step, Some("unexpected"), true)
            .is_err()
    );
    store.finish_run(job, run, step, true).unwrap();
}

#[test]
fn concurrent_fresh_opens_all_enable_wal_and_create_jobs() {
    const WORKERS: usize = 4;
    for _ in 0..12 {
        let db = Database::new();
        let ready = std::sync::Barrier::new(WORKERS);
        let mut ids = std::thread::scope(|scope| {
            let workers: Vec<_> = (0..WORKERS)
                .map(|_| {
                    scope.spawn(|| {
                        ready.wait();
                        db.open().create_job("concurrent startup").unwrap()
                    })
                })
                .collect();
            workers
                .into_iter()
                .map(|worker| worker.join().unwrap())
                .collect::<Vec<_>>()
        });
        ids.sort_unstable();
        assert_eq!(ids, [1, 2, 3, 4]);
    }
}
