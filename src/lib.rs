use rusqlite::{
    Connection, ErrorCode, OptionalExtension, Transaction, TransactionBehavior, params,
};
use std::fmt::Write;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TaskStatus {
    Queued,
    Running,
    Succeeded,
    Failed,
    Uncertain,
}

impl TaskStatus {
    fn as_str(&self) -> &'static str {
        match self {
            Self::Queued => "Queued",
            Self::Running => "Running",
            Self::Succeeded => "Succeeded",
            Self::Failed => "Failed",
            Self::Uncertain => "Uncertain",
        }
    }

    fn from_str(value: &str) -> Result<Self, String> {
        match value {
            "Queued" => Ok(Self::Queued),
            "Running" => Ok(Self::Running),
            "Succeeded" => Ok(Self::Succeeded),
            "Failed" => Ok(Self::Failed),
            "Uncertain" => Ok(Self::Uncertain),
            _ => Err(format!("unknown task status in database: {value}")),
        }
    }

    fn can_transition_to(&self, next: &Self) -> bool {
        matches!(
            (self, next),
            (Self::Queued, Self::Running)
                | (
                    Self::Running,
                    Self::Succeeded | Self::Failed | Self::Uncertain
                )
                | (
                    Self::Uncertain,
                    Self::Succeeded | Self::Failed | Self::Uncertain
                )
        )
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Task {
    pub id: i64,
    pub title: String,
    pub status: TaskStatus,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommandRecord {
    pub command: String,
    pub exit_code: i32,
    pub output_summary: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TaskEvent {
    pub task_id: i64,
    pub from_status: TaskStatus,
    pub to_status: TaskStatus,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JobEvent {
    pub sequence: i64,
    pub kind: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AllowedCommand {
    GitStatusShort,
    GitDiffNames { base_sha: String },
    CargoTest,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExecutionRecord {
    pub run_id: Option<i64>,
    pub step_id: Option<i64>,
    pub command: String,
    pub working_directory: String,
    pub exit_code: i32,
    pub stdout_summary: String,
    pub stderr_summary: String,
    pub timed_out: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct LlmCallRecord {
    pub run_id: Option<i64>,
    pub step_id: Option<i64>,
    pub provider: String,
    pub model: String,
    pub prompt_tokens: i64,
    pub completion_tokens: i64,
    pub total_tokens: i64,
    pub ttft_ms: i64,
    pub latency_ms: i64,
    pub estimated_cost_usd: f64,
    pub retry_count: i64,
    pub fallback_used: bool,
    pub status: String,
    pub error_kind: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ApprovalEvidence {
    pub diff_summary: String,
    pub test_summary: String,
}

pub const DEFAULT_LEASE_TTL_MS: i64 = 30_000;

fn time_since_epoch() -> Duration {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
}

fn now_epoch_ms() -> i64 {
    time_since_epoch().as_millis() as i64
}

#[cfg(unix)]
pub fn is_process_alive(pid: i64) -> bool {
    let Ok(pid) = i32::try_from(pid) else {
        return false;
    };
    if pid <= 0 {
        return false;
    }
    unsafe extern "C" {
        fn kill(pid: i32, sig: i32) -> i32;
    }
    // Signal 0 checks the process without delivering a signal.
    let rc = unsafe { kill(pid, 0) };
    rc == 0 || std::io::Error::last_os_error().kind() == std::io::ErrorKind::PermissionDenied
}

#[cfg(not(unix))]
pub fn is_process_alive(_pid: i64) -> bool {
    true
}

fn new_lease_id(worker_pid: i64) -> String {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let nanos = time_since_epoch().as_nanos();
    let sequence = NEXT.fetch_add(1, Ordering::Relaxed);
    format!("{worker_pid}-{nanos}-{sequence}")
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RunLease {
    pub run_id: i64,
    pub step_id: i64,
    pub worker_pid: i64,
    pub lease_id: String,
    pub heartbeat_at: i64,
    pub lease_expires_at: i64,
}

pub struct TaskStore {
    connection: Connection,
}

impl TaskStore {
    pub fn open(path: &str) -> Result<Self, String> {
        let mut connection = Connection::open(path).map_err(|error| error.to_string())?;
        connection
            .execute_batch("PRAGMA busy_timeout = 5000;")
            .map_err(|error| error.to_string())?;
        let wal_deadline = Instant::now() + Duration::from_millis(5000);
        loop {
            match connection.execute_batch("PRAGMA journal_mode = WAL;") {
                Ok(()) => break,
                // SQLite may skip the busy handler while upgrading a lock to change journal mode.
                Err(error)
                    if error.sqlite_error_code() == Some(ErrorCode::DatabaseBusy)
                        && Instant::now() < wal_deadline =>
                {
                    thread::sleep(Duration::from_millis(10));
                }
                Err(error) => return Err(format!("cannot enable WAL: {error}")),
            }
        }
        connection
            .execute_batch("PRAGMA synchronous = NORMAL;")
            .map_err(|error| error.to_string())?;
        let transaction = connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|error| error.to_string())?;
        transaction
            .execute_batch(
                "
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS command_records (
                    id INTEGER PRIMARY KEY,
                    command TEXT NOT NULL,
                    exit_code INTEGER NOT NULL,
                    output_summary TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_events (
                    id INTEGER PRIMARY KEY,
                    task_id INTEGER NOT NULL,
                    from_status TEXT NOT NULL,
                    to_status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY,
                    job_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    worker_pid INTEGER,
                    lease_id TEXT,
                    heartbeat_at INTEGER,
                    lease_expires_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS steps (
                    id INTEGER PRIMARY KEY,
                    run_id INTEGER NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    job_id INTEGER NOT NULL,
                    sequence INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    PRIMARY KEY (job_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS execution_records (
                    id INTEGER PRIMARY KEY,
                    command TEXT NOT NULL,
                    working_directory TEXT NOT NULL,
                    exit_code INTEGER NOT NULL,
                    stdout_summary TEXT NOT NULL,
                    stderr_summary TEXT NOT NULL,
                    timed_out INTEGER NOT NULL,
                    run_id INTEGER,
                    step_id INTEGER
                );
                CREATE TABLE IF NOT EXISTS llm_calls (
                    id INTEGER PRIMARY KEY,
                    run_id INTEGER,
                    step_id INTEGER,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL,
                    completion_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    ttft_ms INTEGER NOT NULL,
                    latency_ms INTEGER NOT NULL,
                    estimated_cost_usd REAL NOT NULL,
                    retry_count INTEGER NOT NULL,
                    fallback_used INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    error_kind TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approval_evidence (
                    id INTEGER PRIMARY KEY,
                    diff_summary TEXT NOT NULL,
                    test_summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    run_id INTEGER
                );
                ",
            )
            .map_err(|error| error.to_string())?;
        migrate_columns(
            &transaction,
            "execution_records",
            &[("run_id", "INTEGER"), ("step_id", "INTEGER")],
        )
        .map_err(|error| error.to_string())?;
        migrate_columns(&transaction, "approval_evidence", &[("run_id", "INTEGER")])
            .map_err(|error| error.to_string())?;
        migrate_columns(
            &transaction,
            "runs",
            &[
                ("worker_pid", "INTEGER"),
                ("lease_id", "TEXT"),
                ("heartbeat_at", "INTEGER"),
                ("lease_expires_at", "INTEGER"),
            ],
        )
        .map_err(|error| error.to_string())?;
        transaction.commit().map_err(|error| error.to_string())?;
        Ok(Self { connection })
    }

    pub fn create_job(&mut self, title: &str) -> Result<i64, String> {
        let transaction = self
            .connection
            .transaction()
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO jobs (title, status) VALUES (?1, 'Queued')",
                params![title],
            )
            .map_err(|error| error.to_string())?;
        let id = transaction.last_insert_rowid();
        append_event(&transaction, id, "JobCreated").map_err(|error| error.to_string())?;
        transaction.commit().map_err(|error| error.to_string())?;
        Ok(id)
    }

    pub fn start_run_demo(&mut self, job_id: i64, fail: bool) -> Result<i64, String> {
        let tx = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|error| error.to_string())?;
        let status = job_status(&tx, job_id)?;
        if status != "Queued" {
            return Err(format!("cannot start job #{job_id} from {status}"));
        }
        let (run_id, step_id) =
            start_run_rows(&tx, job_id, None).map_err(|error| error.to_string())?;
        finish_run_rows(&tx, job_id, run_id, step_id, None, !fail)?;
        tx.commit().map_err(|error| error.to_string())?;
        Ok(run_id)
    }

    pub fn begin_run(&mut self, job_id: i64) -> Result<(i64, i64), String> {
        let tx = self.begin_run_transaction(job_id)?;
        let ids = start_run_rows(&tx, job_id, None).map_err(|error| error.to_string())?;
        tx.commit().map_err(|error| error.to_string())?;
        Ok(ids)
    }

    pub fn begin_run_with_lease(
        &mut self,
        job_id: i64,
        worker_pid: i64,
        lease_ttl_ms: i64,
        lease_id: Option<&str>,
    ) -> Result<RunLease, String> {
        if worker_pid <= 0 || lease_ttl_ms <= 0 || lease_id == Some("") {
            return Err(
                "worker PID and lease TTL must be positive and lease ID must be nonempty"
                    .to_owned(),
            );
        }
        let tx = self.begin_run_transaction(job_id)?;
        let lease_id = lease_id.map_or_else(|| new_lease_id(worker_pid), str::to_owned);
        let heartbeat_at = now_epoch_ms();
        let lease_expires_at = heartbeat_at.saturating_add(lease_ttl_ms);
        let (run_id, step_id) = start_run_rows(
            &tx,
            job_id,
            Some((worker_pid, &lease_id, heartbeat_at, lease_expires_at)),
        )
        .map_err(|error| error.to_string())?;
        tx.commit().map_err(|error| error.to_string())?;
        Ok(RunLease {
            run_id,
            step_id,
            worker_pid,
            lease_id,
            heartbeat_at,
            lease_expires_at,
        })
    }

    fn begin_run_transaction(&mut self, job_id: i64) -> Result<Transaction<'_>, String> {
        let tx = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|error| error.to_string())?;
        let status = job_status(&tx, job_id)?;
        if !matches!(status.as_str(), "Queued" | "Uncertain") {
            return Err(format!("cannot start job #{job_id} from {status}"));
        }
        Ok(tx)
    }

    pub fn renew_lease(
        &mut self,
        run_id: i64,
        lease_id: &str,
        lease_ttl_ms: i64,
    ) -> Result<i64, String> {
        if lease_id.is_empty() || lease_ttl_ms <= 0 {
            return Err("lease ID must be nonempty and lease TTL must be positive".to_owned());
        }
        let tx = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|error| error.to_string())?;
        let now = now_epoch_ms();
        let expires_at = now.saturating_add(lease_ttl_ms);
        let updated = tx
            .execute(
                "UPDATE runs SET heartbeat_at = ?1, lease_expires_at = ?2
             WHERE id = ?3 AND status = 'Running' AND lease_id = ?4",
                params![now, expires_at, run_id, lease_id],
            )
            .map_err(|error| error.to_string())?;
        if updated != 1 {
            return Err(format!(
                "cannot renew run #{run_id}: lease mismatch or run no longer Running"
            ));
        }
        tx.commit().map_err(|error| error.to_string())?;
        Ok(expires_at)
    }

    pub fn finish_run(
        &mut self,
        job_id: i64,
        run_id: i64,
        step_id: i64,
        succeeded: bool,
    ) -> Result<(), String> {
        self.finish_run_with_lease(job_id, run_id, step_id, None, succeeded)
    }

    pub fn finish_run_with_lease(
        &mut self,
        job_id: i64,
        run_id: i64,
        step_id: i64,
        lease_id: Option<&str>,
        succeeded: bool,
    ) -> Result<(), String> {
        let tx = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|error| error.to_string())?;
        finish_run_rows(&tx, job_id, run_id, step_id, lease_id, succeeded)?;
        tx.commit().map_err(|error| error.to_string())
    }

    pub fn reconcile_interrupted_runs(&mut self) -> Result<Vec<i64>, String> {
        self.reconcile_stale_runs(None, false)
    }

    pub fn reconcile_stale_runs(
        &mut self,
        now_ms: Option<i64>,
        force_all: bool,
    ) -> Result<Vec<i64>, String> {
        let tx = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|error| error.to_string())?;
        let reconciled = reconcile_rows(&tx, now_ms.unwrap_or_else(now_epoch_ms), force_all)
            .map_err(|error| error.to_string())?;
        tx.commit().map_err(|error| error.to_string())?;
        Ok(reconciled)
    }

    pub fn list_job_events(&self, job_id: i64) -> Result<Vec<JobEvent>, String> {
        let mut statement = self
            .connection
            .prepare("SELECT sequence, kind FROM events WHERE job_id = ?1 ORDER BY sequence")
            .map_err(|error| error.to_string())?;
        statement
            .query_map(params![job_id], |row| {
                Ok(JobEvent {
                    sequence: row.get(0)?,
                    kind: row.get(1)?,
                })
            })
            .map_err(|error| error.to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|error| error.to_string())
    }

    pub fn record_execution(&self, record: &ExecutionRecord) -> Result<(), String> {
        self.connection.execute(
            "INSERT INTO execution_records
                (run_id, step_id, command, working_directory, exit_code, stdout_summary, stderr_summary, timed_out)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![record.run_id, record.step_id, record.command, record.working_directory,
                record.exit_code, record.stdout_summary, record.stderr_summary, record.timed_out],
        ).map_err(|error| error.to_string())?;
        Ok(())
    }

    pub fn list_execution_records(
        &self,
        run_id: Option<i64>,
    ) -> Result<Vec<ExecutionRecord>, String> {
        let mut statement = self.connection.prepare(
            "SELECT run_id, step_id, command, working_directory, exit_code, stdout_summary, stderr_summary, timed_out
             FROM execution_records WHERE ?1 IS NULL OR run_id = ?1 ORDER BY id",
        ).map_err(|error| error.to_string())?;
        statement
            .query_map([run_id], |row| {
                Ok(ExecutionRecord {
                    run_id: row.get(0)?,
                    step_id: row.get(1)?,
                    command: row.get(2)?,
                    working_directory: row.get(3)?,
                    exit_code: row.get(4)?,
                    stdout_summary: row.get(5)?,
                    stderr_summary: row.get(6)?,
                    timed_out: row.get(7)?,
                })
            })
            .and_then(Iterator::collect)
            .map_err(|error| error.to_string())
    }

    pub fn record_llm_call(&self, call: &LlmCallRecord) -> Result<i64, String> {
        if !call.estimated_cost_usd.is_finite() || call.estimated_cost_usd < 0.0 {
            return Err("estimated cost must be finite and nonnegative".to_owned());
        }
        self.connection
            .execute(
                "INSERT INTO llm_calls (run_id, step_id, provider, model, prompt_tokens,
                completion_tokens, total_tokens, ttft_ms, latency_ms, estimated_cost_usd,
                retry_count, fallback_used, status, error_kind)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14)",
                params![
                    call.run_id,
                    call.step_id,
                    call.provider,
                    call.model,
                    call.prompt_tokens,
                    call.completion_tokens,
                    call.total_tokens,
                    call.ttft_ms,
                    call.latency_ms,
                    call.estimated_cost_usd,
                    call.retry_count,
                    call.fallback_used,
                    call.status,
                    call.error_kind
                ],
            )
            .map_err(|error| error.to_string())?;
        Ok(self.connection.last_insert_rowid())
    }

    pub fn list_llm_calls(&self, run_id: Option<i64>) -> Result<Vec<LlmCallRecord>, String> {
        let mut statement = self
            .connection
            .prepare(
                "SELECT run_id, step_id, provider, model, prompt_tokens, completion_tokens,
                total_tokens, ttft_ms, latency_ms, estimated_cost_usd, retry_count,
                fallback_used, status, error_kind
             FROM llm_calls WHERE ?1 IS NULL OR run_id = ?1 ORDER BY id",
            )
            .map_err(|error| error.to_string())?;
        statement
            .query_map([run_id], |row| {
                Ok(LlmCallRecord {
                    run_id: row.get(0)?,
                    step_id: row.get(1)?,
                    provider: row.get(2)?,
                    model: row.get(3)?,
                    prompt_tokens: row.get(4)?,
                    completion_tokens: row.get(5)?,
                    total_tokens: row.get(6)?,
                    ttft_ms: row.get(7)?,
                    latency_ms: row.get(8)?,
                    estimated_cost_usd: row.get(9)?,
                    retry_count: row.get(10)?,
                    fallback_used: row.get(11)?,
                    status: row.get(12)?,
                    error_kind: row.get(13)?,
                })
            })
            .and_then(Iterator::collect)
            .map_err(|error| error.to_string())
    }

    pub fn job_trace_json(&self, job_id: i64) -> Result<String, String> {
        let tx = self
            .connection
            .unchecked_transaction()
            .map_err(|error| error.to_string())?;
        let (title, status): (String, String) = tx
            .query_row(
                "SELECT title, status FROM jobs WHERE id = ?1",
                [job_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .map_err(|error| format!("cannot trace job #{job_id}: {error}"))?;
        let runs = {
            let mut statement = tx
                .prepare(
                    "SELECT id, status, worker_pid, lease_id, heartbeat_at, lease_expires_at
                 FROM runs WHERE job_id = ?1 ORDER BY id",
                )
                .map_err(|error| error.to_string())?;
            statement
                .query_map([job_id], |row| {
                    Ok((
                        row.get::<_, i64>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, Option<i64>>(2)?,
                        row.get::<_, Option<String>>(3)?,
                        row.get::<_, Option<i64>>(4)?,
                        row.get::<_, Option<i64>>(5)?,
                    ))
                })
                .and_then(Iterator::collect::<rusqlite::Result<Vec<_>>>)
                .map_err(|error| error.to_string())?
        };
        let events = json_array(self.list_job_events(job_id)?.iter().map(|event| {
            format!(
                r#"{{"sequence":{},"kind":{}}}"#,
                event.sequence,
                json_string(&event.kind)
            )
        }));
        let mut run_items = Vec::new();
        let mut executions = Vec::new();
        let mut llm_calls = Vec::new();
        for (run_id, status, worker_pid, lease_id, heartbeat_at, expires_at) in runs {
            let steps = status_rows(
                &tx,
                "SELECT id, status FROM steps WHERE run_id = ?1 ORDER BY id",
                run_id,
            )
            .map_err(|error| error.to_string())?;
            let steps =
                json_array(steps.iter().map(|(id, status)| {
                    format!(r#"{{"id":{id},"status":{}}}"#, json_string(status))
                }));
            run_items.push(format!(
                r#"{{"id":{},"status":{},"worker_pid":{},"lease_id":{},"heartbeat_at":{},"lease_expires_at":{},"steps":{}}}"#,
                run_id,
                json_string(&status),
                json_id(worker_pid),
                lease_id.as_deref().map_or_else(|| "null".to_owned(), json_string),
                json_id(heartbeat_at),
                json_id(expires_at),
                steps,
            ));
            executions.extend(
                self.list_execution_records(Some(run_id))?
                    .iter()
                    .map(execution_json),
            );
            llm_calls.extend(self.list_llm_calls(Some(run_id))?.iter().map(llm_call_json));
        }
        let approvals = {
            let mut statement = tx.prepare(
                "SELECT a.run_id, a.diff_summary, a.test_summary, a.status FROM approval_evidence a
                 JOIN runs r ON r.id = a.run_id WHERE r.job_id = ?1 ORDER BY a.id",
            ).map_err(|error| error.to_string())?;
            let rows = statement
                .query_map([job_id], |row| {
                    Ok(format!(
                        r#"{{"run_id":{},"diff_summary":{},"test_summary":{},"status":{}}}"#,
                        row.get::<_, i64>(0)?,
                        json_string(&row.get::<_, String>(1)?),
                        json_string(&row.get::<_, String>(2)?),
                        json_string(&row.get::<_, String>(3)?)
                    ))
                })
                .and_then(|rows| rows.collect::<rusqlite::Result<Vec<_>>>())
                .map_err(|error| error.to_string())?;
            json_array(rows)
        };
        tx.commit().map_err(|error| error.to_string())?;
        Ok(format!(
            concat!(
                r#"{{"job_id":{},"title":{},"status":{},"runs":{},"events":{},"#,
                r#""execution_records":{},"llm_calls":{},"approval_evidence":{}}}"#
            ),
            job_id,
            json_string(&title),
            json_string(&status),
            json_array(run_items),
            events,
            json_array(executions),
            json_array(llm_calls),
            approvals,
        ))
    }

    pub fn record_approval_evidence(&self, evidence: &ApprovalEvidence) -> Result<(), String> {
        self.connection.execute(
            "INSERT INTO approval_evidence (diff_summary, test_summary, status) VALUES (?1, ?2, 'ApprovalRequired')",
            params![evidence.diff_summary, evidence.test_summary],
        ).map_err(|error| error.to_string())?;
        Ok(())
    }

    pub fn list_approval_evidence(&self) -> Result<Vec<ApprovalEvidence>, String> {
        let mut statement = self.connection.prepare("SELECT diff_summary, test_summary FROM approval_evidence WHERE status = 'ApprovalRequired' ORDER BY id").map_err(|error| error.to_string())?;
        statement
            .query_map([], |row| {
                Ok(ApprovalEvidence {
                    diff_summary: row.get(0)?,
                    test_summary: row.get(1)?,
                })
            })
            .map_err(|error| error.to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|error| error.to_string())
    }

    pub fn create_task(&self, title: &str) -> Result<Task, String> {
        self.connection
            .execute(
                "INSERT INTO tasks (title, status) VALUES (?1, ?2)",
                params![title, TaskStatus::Queued.as_str()],
            )
            .map_err(|error| error.to_string())?;
        Ok(Task {
            id: self.connection.last_insert_rowid(),
            title: title.to_owned(),
            status: TaskStatus::Queued,
        })
    }

    pub fn list_tasks(&self) -> Result<Vec<Task>, String> {
        let mut statement = self
            .connection
            .prepare("SELECT id, title, status FROM tasks ORDER BY id")
            .map_err(|error| error.to_string())?;
        let rows = statement
            .query_map([], |row| {
                let status: String = row.get(2)?;
                let status = TaskStatus::from_str(&status)
                    .map_err(|message| rusqlite::Error::ToSqlConversionFailure(message.into()))?;
                Ok(Task {
                    id: row.get(0)?,
                    title: row.get(1)?,
                    status,
                })
            })
            .map_err(|error| error.to_string())?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|error| error.to_string())
    }

    pub fn transition_task_status(&self, task_id: i64, next: TaskStatus) -> Result<Task, String> {
        let current: String = self
            .connection
            .query_row(
                "SELECT status FROM tasks WHERE id = ?1",
                params![task_id],
                |row| row.get(0),
            )
            .map_err(|error| format!("could not load task #{task_id}: {error}"))?;
        let current = TaskStatus::from_str(&current)?;

        if !current.can_transition_to(&next) {
            return Err(format!(
                "invalid task status transition: {} -> {}",
                current.as_str(),
                next.as_str()
            ));
        }

        self.connection
            .execute(
                "UPDATE tasks SET status = ?1 WHERE id = ?2",
                params![next.as_str(), task_id],
            )
            .map_err(|error| error.to_string())?;
        self.connection
            .execute(
                "INSERT INTO task_events (task_id, from_status, to_status) VALUES (?1, ?2, ?3)",
                params![task_id, current.as_str(), next.as_str()],
            )
            .map_err(|error| error.to_string())?;

        let title: String = self
            .connection
            .query_row(
                "SELECT title FROM tasks WHERE id = ?1",
                params![task_id],
                |row| row.get(0),
            )
            .map_err(|error| error.to_string())?;
        Ok(Task {
            id: task_id,
            title,
            status: next,
        })
    }

    pub fn list_task_events(&self, task_id: i64) -> Result<Vec<TaskEvent>, String> {
        let mut statement = self
            .connection
            .prepare(
                "SELECT task_id, from_status, to_status FROM task_events WHERE task_id = ?1 ORDER BY id",
            )
            .map_err(|error| error.to_string())?;
        let rows = statement
            .query_map(params![task_id], |row| {
                let from_status: String = row.get(1)?;
                let to_status: String = row.get(2)?;
                Ok(TaskEvent {
                    task_id: row.get(0)?,
                    from_status: TaskStatus::from_str(&from_status).map_err(|message| {
                        rusqlite::Error::ToSqlConversionFailure(message.into())
                    })?,
                    to_status: TaskStatus::from_str(&to_status).map_err(|message| {
                        rusqlite::Error::ToSqlConversionFailure(message.into())
                    })?,
                })
            })
            .map_err(|error| error.to_string())?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|error| error.to_string())
    }

    pub fn record_command(&self, record: &CommandRecord) -> Result<(), String> {
        self.connection
            .execute(
                "INSERT INTO command_records (command, exit_code, output_summary) VALUES (?1, ?2, ?3)",
                params![record.command, record.exit_code, record.output_summary],
            )
            .map_err(|error| error.to_string())?;
        Ok(())
    }

    pub fn list_command_records(&self) -> Result<Vec<CommandRecord>, String> {
        let mut statement = self
            .connection
            .prepare("SELECT command, exit_code, output_summary FROM command_records ORDER BY id")
            .map_err(|error| error.to_string())?;
        let rows = statement
            .query_map([], |row| {
                Ok(CommandRecord {
                    command: row.get(0)?,
                    exit_code: row.get(1)?,
                    output_summary: row.get(2)?,
                })
            })
            .map_err(|error| error.to_string())?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|error| error.to_string())
    }
}

fn migrate_columns(
    tx: &Transaction<'_>,
    table: &str,
    columns: &[(&str, &str)],
) -> rusqlite::Result<()> {
    let mut statement = tx.prepare(&format!("PRAGMA table_info({table})"))?;
    let existing = statement
        .query_map([], |row| row.get::<_, String>(1))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    drop(statement);
    for (column, sql_type) in columns {
        if !existing
            .iter()
            .any(|name| name.eq_ignore_ascii_case(column))
        {
            tx.execute(
                &format!("ALTER TABLE {table} ADD COLUMN {column} {sql_type}"),
                [],
            )?;
        }
    }
    Ok(())
}

fn next_event_sequence(tx: &Transaction<'_>, job_id: i64) -> rusqlite::Result<i64> {
    tx.query_row(
        "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE job_id = ?1",
        [job_id],
        |row| row.get(0),
    )
}

fn append_event(tx: &Transaction<'_>, job_id: i64, kind: &str) -> rusqlite::Result<()> {
    let sequence = next_event_sequence(tx, job_id)?;
    tx.execute(
        "INSERT INTO events (job_id, sequence, kind) VALUES (?1, ?2, ?3)",
        params![job_id, sequence, kind],
    )?;
    Ok(())
}

fn job_status(tx: &Transaction<'_>, job_id: i64) -> Result<String, String> {
    tx.query_row("SELECT status FROM jobs WHERE id = ?1", [job_id], |row| {
        row.get(0)
    })
    .map_err(|error| format!("cannot start job #{job_id}: {error}"))
}

fn start_run_rows(
    tx: &Transaction<'_>,
    job_id: i64,
    lease: Option<(i64, &str, i64, i64)>,
) -> rusqlite::Result<(i64, i64)> {
    tx.execute("UPDATE jobs SET status = 'Running' WHERE id = ?1", [job_id])?;
    append_event(tx, job_id, "JobStarted")?;
    let (worker_pid, lease_id, heartbeat_at, expires_at) = lease
        .map_or((None, None, None, None), |(pid, id, heartbeat, expires)| {
            (Some(pid), Some(id), Some(heartbeat), Some(expires))
        });
    tx.execute(
        "INSERT INTO runs (job_id, status, worker_pid, lease_id, heartbeat_at, lease_expires_at)
         VALUES (?1, 'Running', ?2, ?3, ?4, ?5)",
        params![job_id, worker_pid, lease_id, heartbeat_at, expires_at],
    )?;
    let run_id = tx.last_insert_rowid();
    append_event(tx, job_id, "RunStarted")?;
    tx.execute(
        "INSERT INTO steps (run_id, status) VALUES (?1, 'Running')",
        [run_id],
    )?;
    let step_id = tx.last_insert_rowid();
    append_event(tx, job_id, "StepStarted")?;
    Ok((run_id, step_id))
}

fn finish_run_rows(
    tx: &Transaction<'_>,
    job_id: i64,
    run_id: i64,
    step_id: i64,
    lease_id: Option<&str>,
    succeeded: bool,
) -> Result<(), String> {
    let stored_lease: Option<Option<String>> = tx
        .query_row(
            "SELECT r.lease_id FROM jobs j JOIN runs r ON r.job_id = j.id JOIN steps s ON s.run_id = r.id
             WHERE j.id = ?1 AND r.id = ?2 AND s.id = ?3
               AND j.status = 'Running' AND r.status = 'Running' AND s.status = 'Running'",
            params![job_id, run_id, step_id],
            |row| row.get(0),
        )
        .optional()
        .map_err(|error| error.to_string())?;
    let Some(stored_lease) = stored_lease else {
        return Err(format!(
            "job #{job_id}, run #{run_id}, and step #{step_id} must belong together and be Running"
        ));
    };
    if stored_lease.as_deref() != lease_id {
        return Err(format!("cannot finish run #{run_id}: lease mismatch"));
    }
    let status = if succeeded { "Succeeded" } else { "Failed" };
    for (table, id, entity) in [
        ("steps", step_id, "Step"),
        ("runs", run_id, "Run"),
        ("jobs", job_id, "Job"),
    ] {
        tx.execute(
            &format!("UPDATE {table} SET status = ?1 WHERE id = ?2"),
            params![status, id],
        )
        .map_err(|error| error.to_string())?;
        append_event(tx, job_id, &format!("{entity}{status}"))
            .map_err(|error| error.to_string())?;
    }
    Ok(())
}

fn reconcile_rows(tx: &Transaction<'_>, now: i64, force_all: bool) -> rusqlite::Result<Vec<i64>> {
    let mut statement = tx.prepare(
        "SELECT id, job_id, worker_pid, lease_id, lease_expires_at
         FROM runs WHERE status = 'Running' ORDER BY id",
    )?;
    let running = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, Option<i64>>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, Option<i64>>(4)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut reconciled = Vec::new();
    for (run_id, job_id, worker_pid, lease_id, expires_at) in running {
        let unleased = worker_pid.is_none() && lease_id.is_none() && expires_at.is_none();
        let stale = force_all
            || unleased
            || expires_at.is_some_and(|expiry| expiry <= now)
            || worker_pid.is_some_and(|pid| !is_process_alive(pid));
        if !stale {
            continue;
        }
        tx.execute(
            "UPDATE steps SET status = 'Uncertain' WHERE run_id = ?1 AND status = 'Running'",
            [run_id],
        )?;
        tx.execute(
            "UPDATE runs SET status = 'Uncertain' WHERE id = ?1",
            [run_id],
        )?;
        tx.execute(
            "UPDATE jobs SET status = 'Uncertain' WHERE id = ?1 AND status = 'Running'",
            [job_id],
        )?;
        append_event(tx, job_id, "RunReconciledUncertain")?;
        reconciled.push(run_id);
    }
    Ok(reconciled)
}

fn status_rows(tx: &Transaction<'_>, sql: &str, id: i64) -> rusqlite::Result<Vec<(i64, String)>> {
    tx.prepare(sql)?
        .query_map([id], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect()
}

fn json_array(items: impl IntoIterator<Item = String>) -> String {
    format!("[{}]", items.into_iter().collect::<Vec<_>>().join(","))
}

fn json_string(value: &str) -> String {
    let mut escaped = String::from("\"");
    for ch in value.chars() {
        match ch {
            '"' => escaped.push_str("\\\""),
            '\\' => escaped.push_str("\\\\"),
            '\n' => escaped.push_str("\\n"),
            '\r' => escaped.push_str("\\r"),
            '\t' => escaped.push_str("\\t"),
            '\0'..='\u{1f}' => write!(escaped, "\\u{:04x}", ch as u32).unwrap(),
            _ => escaped.push(ch),
        }
    }
    escaped.push('"');
    escaped
}

fn json_id(id: Option<i64>) -> String {
    id.map_or_else(|| "null".to_owned(), |id| id.to_string())
}

fn execution_json(record: &ExecutionRecord) -> String {
    format!(
        concat!(
            r#"{{"run_id":{},"step_id":{},"command":{},"working_directory":{},"exit_code":{},"#,
            r#""stdout_summary":{},"stderr_summary":{},"timed_out":{}}}"#
        ),
        json_id(record.run_id),
        json_id(record.step_id),
        json_string(&record.command),
        json_string(&record.working_directory),
        record.exit_code,
        json_string(&record.stdout_summary),
        json_string(&record.stderr_summary),
        record.timed_out,
    )
}

fn llm_call_json(call: &LlmCallRecord) -> String {
    let cost = if call.estimated_cost_usd.is_finite() {
        call.estimated_cost_usd.to_string()
    } else {
        "null".to_owned()
    };
    format!(
        concat!(
            r#"{{"run_id":{},"step_id":{},"provider":{},"model":{},"prompt_tokens":{},"#,
            r#""completion_tokens":{},"total_tokens":{},"ttft_ms":{},"latency_ms":{},"estimated_cost_usd":{},"#,
            r#""retry_count":{},"fallback_used":{},"status":{},"error_kind":{}}}"#
        ),
        json_id(call.run_id),
        json_id(call.step_id),
        json_string(&call.provider),
        json_string(&call.model),
        call.prompt_tokens,
        call.completion_tokens,
        call.total_tokens,
        call.ttft_ms,
        call.latency_ms,
        cost,
        call.retry_count,
        call.fallback_used,
        json_string(&call.status),
        json_string(&call.error_kind),
    )
}

pub fn run_git_status(repository: &Path) -> Result<CommandRecord, String> {
    let output = Command::new("git")
        .arg("status")
        .current_dir(repository)
        .output()
        .map_err(|error| format!("could not run git status: {error}"))?;
    let exit_code = output.status.code().unwrap_or(-1);
    let output_summary = format!(
        "stdout: {} stderr: {}",
        String::from_utf8_lossy(&output.stdout).trim(),
        String::from_utf8_lossy(&output.stderr).trim()
    );
    Ok(CommandRecord {
        command: "git status".to_owned(),
        exit_code,
        output_summary,
    })
}

pub fn validate_changed_paths(paths: &[String], allowed_prefixes: &[String]) -> Option<String> {
    paths
        .iter()
        .find(|path| {
            !allowed_prefixes.iter().any(|prefix| {
                if prefix.ends_with('/') {
                    path.starts_with(prefix)
                } else {
                    *path == prefix
                        || path
                            .strip_prefix(prefix)
                            .is_some_and(|rest| rest.starts_with('/'))
                }
            })
        })
        .cloned()
}

pub fn changed_paths_since(repository: &Path, base_sha: &str) -> Result<Vec<String>, String> {
    let revision = git_output(
        repository,
        &[
            "rev-parse",
            "--verify",
            "--end-of-options",
            &format!("{base_sha}^{{commit}}"),
        ],
    )?;
    let revision = revision.trim();
    let diff = git_output(
        repository,
        &[
            "diff",
            "--no-ext-diff",
            "--no-renames",
            "--name-only",
            "-z",
            revision,
            "--",
        ],
    )?;
    let untracked = git_output(
        repository,
        &["ls-files", "--others", "--exclude-standard", "-z", "--"],
    )?;
    let mut paths: Vec<_> = diff
        .split('\0')
        .chain(untracked.split('\0'))
        .filter(|path| !path.is_empty())
        .map(str::to_owned)
        .collect();
    paths.sort_unstable();
    paths.dedup();
    Ok(paths)
}

fn git_output(repository: &Path, args: &[&str]) -> Result<String, String> {
    let output = Command::new("git")
        .args(args)
        .current_dir(repository)
        .output()
        .map_err(|error| format!("could not inspect Git changes: {error}"))?;
    if !output.status.success() {
        return Err(format!(
            "git {} failed: {}",
            args[0],
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

pub fn run_allowed_command(
    repository: &Path,
    command: AllowedCommand,
    timeout: Duration,
) -> Result<ExecutionRecord, String> {
    let (program, arguments, label) = match command {
        AllowedCommand::GitStatusShort => (
            "git",
            vec!["status".to_owned(), "--short".to_owned()],
            "git status --short".to_owned(),
        ),
        AllowedCommand::GitDiffNames { base_sha } => (
            "git",
            vec!["diff".to_owned(), "--name-only".to_owned(), base_sha],
            "git diff --name-only".to_owned(),
        ),
        AllowedCommand::CargoTest => (
            "cargo",
            vec![
                "test".to_owned(),
                "--manifest-path".to_owned(),
                "Cargo.toml".to_owned(),
            ],
            "cargo test".to_owned(),
        ),
    };
    let mut child = Command::new(program)
        .args(&arguments)
        .current_dir(repository)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("could not start {label}: {error}"))?;
    let started = Instant::now();
    let mut timed_out = false;
    loop {
        if child
            .try_wait()
            .map_err(|error| error.to_string())?
            .is_some()
        {
            break;
        }
        if started.elapsed() >= timeout {
            child
                .kill()
                .map_err(|error| format!("could not stop timed-out command: {error}"))?;
            timed_out = true;
            break;
        }
        thread::sleep(Duration::from_millis(10));
    }
    let output = child
        .wait_with_output()
        .map_err(|error| error.to_string())?;
    Ok(ExecutionRecord {
        run_id: None,
        step_id: None,
        command: label,
        working_directory: repository.display().to_string(),
        exit_code: output.status.code().unwrap_or(-1),
        stdout_summary: String::from_utf8_lossy(&output.stdout).trim().to_owned(),
        stderr_summary: String::from_utf8_lossy(&output.stderr).trim().to_owned(),
        timed_out,
    })
}

pub fn usage() -> &'static str {
    "Usage:
  reliable-coding-agent-runtime create <title> [--db PATH]
  reliable-coding-agent-runtime list [--db PATH]
  reliable-coding-agent-runtime run-status --repo PATH [--db PATH]
  reliable-coding-agent-runtime controlled-status --repo PATH [--db PATH]
  reliable-coding-agent-runtime history [--db PATH]
  reliable-coding-agent-runtime check-scope --repo PATH --base SHA [--allow PREFIX]... [--db PATH]
  reliable-coding-agent-runtime prepare-approval --repo PATH --base SHA --allow PREFIX [--db PATH]
  reliable-coding-agent-runtime approvals [--db PATH]
  reliable-coding-agent-runtime create-job <title> [--db PATH]
  reliable-coding-agent-runtime start-run <job_id> [--fail] [--db PATH]
  reliable-coding-agent-runtime events <job_id> [--db PATH]
  reliable-coding-agent-runtime begin-run <job_id> [--worker-pid PID] [--lease-ttl-ms MS] [--lease-id ID] [--db PATH]
  reliable-coding-agent-runtime heartbeat <run_id> --lease-id ID [--lease-ttl-ms MS] [--db PATH]
  reliable-coding-agent-runtime finish-run <job_id> <run_id> <step_id> (--succeeded | --failed) [--lease-id ID] [--db PATH]
  reliable-coding-agent-runtime reconcile [--force] [--db PATH]
  reliable-coding-agent-runtime record-llm-call --run-id N --step-id N --provider P --model M --prompt-tokens N --completion-tokens N --ttft-ms N --latency-ms N --cost-usd F --retries N --fallback (true|false) --status S [--error-kind E] [--db PATH]
  reliable-coding-agent-runtime trace <job_id> [--db PATH]"
}

#[cfg(test)]
mod tests {
    use super::{TaskStatus, TaskStore};

    fn temporary_database(name: &str) -> String {
        let path = std::env::temp_dir().join(format!(
            "reliable-runtime-{name}-{}-{}.sqlite",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("current time")
                .as_nanos()
        ));
        path.to_string_lossy().into_owned()
    }

    #[test]
    fn only_running_tasks_can_become_uncertain() {
        let store = TaskStore::open(&temporary_database("uncertain-transition")).unwrap();
        let task = store.create_task("interrupted command").unwrap();

        let error = store
            .transition_task_status(task.id, TaskStatus::Uncertain)
            .unwrap_err();

        assert!(error.contains("Queued"));
        assert!(error.contains("Uncertain"));
    }

    #[test]
    fn uncertain_task_can_be_resolved_to_a_terminal_status() {
        let store = TaskStore::open(&temporary_database("uncertain-resolution")).unwrap();
        let task = store.create_task("interrupted command").unwrap();

        store
            .transition_task_status(task.id, TaskStatus::Running)
            .unwrap();
        store
            .transition_task_status(task.id, TaskStatus::Uncertain)
            .unwrap();
        let resolved = store
            .transition_task_status(task.id, TaskStatus::Succeeded)
            .unwrap();

        assert_eq!(resolved.status, TaskStatus::Succeeded);
    }

    #[test]
    fn entering_uncertain_records_an_immutable_transition_event() {
        let store = TaskStore::open(&temporary_database("uncertain-event")).unwrap();
        let task = store.create_task("interrupted command").unwrap();
        store
            .transition_task_status(task.id, TaskStatus::Running)
            .unwrap();
        store
            .transition_task_status(task.id, TaskStatus::Uncertain)
            .unwrap();

        let events = store.list_task_events(task.id).unwrap();
        let uncertain_event = events.last().unwrap();
        assert_eq!(uncertain_event.from_status, TaskStatus::Running);
        assert_eq!(uncertain_event.to_status, TaskStatus::Uncertain);
    }

    #[test]
    fn rejects_a_changed_path_outside_the_allowlist() {
        let violation = super::validate_changed_paths(
            &["src/lib.rs".to_owned(), "secrets.txt".to_owned()],
            &["src/".to_owned()],
        );

        assert_eq!(violation, Some("secrets.txt".to_owned()));
    }

    #[test]
    fn allowed_command_captures_execution_evidence() {
        let repository = std::env::current_dir().unwrap();
        let record = super::run_allowed_command(
            &repository,
            super::AllowedCommand::GitStatusShort,
            std::time::Duration::from_secs(2),
        )
        .unwrap();

        assert_eq!(record.command, "git status --short");
        assert_eq!(record.exit_code, 0);
        assert!(!record.timed_out);
        assert_eq!(record.working_directory, repository.display().to_string());
    }

    #[test]
    fn allowed_command_is_terminated_when_its_timeout_elapses() {
        let repository = std::env::current_dir().unwrap();
        let record = super::run_allowed_command(
            &repository,
            super::AllowedCommand::CargoTest,
            std::time::Duration::ZERO,
        )
        .unwrap();

        assert!(record.timed_out);
        assert_ne!(record.exit_code, 0);
    }
}
