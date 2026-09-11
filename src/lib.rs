use rusqlite::{Connection, params};
use std::path::Path;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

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
    pub command: String,
    pub working_directory: String,
    pub exit_code: i32,
    pub stdout_summary: String,
    pub stderr_summary: String,
    pub timed_out: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ApprovalEvidence {
    pub diff_summary: String,
    pub test_summary: String,
}

pub struct TaskStore {
    connection: Connection,
}

impl TaskStore {
    pub fn open(path: &str) -> Result<Self, String> {
        let connection = Connection::open(path).map_err(|error| error.to_string())?;
        connection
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
                    status TEXT NOT NULL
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
                    timed_out INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approval_evidence (
                    id INTEGER PRIMARY KEY,
                    diff_summary TEXT NOT NULL,
                    test_summary TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                ",
            )
            .map_err(|error| error.to_string())?;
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
        transaction
            .execute(
                "INSERT INTO events (job_id, sequence, kind) VALUES (?1, 1, 'JobCreated')",
                params![id],
            )
            .map_err(|error| error.to_string())?;
        transaction.commit().map_err(|error| error.to_string())?;
        Ok(id)
    }

    pub fn start_run_demo(&mut self, job_id: i64, fail: bool) -> Result<i64, String> {
        let transaction = self
            .connection
            .transaction()
            .map_err(|error| error.to_string())?;
        let status: String = transaction
            .query_row(
                "SELECT status FROM jobs WHERE id = ?1",
                params![job_id],
                |row| row.get(0),
            )
            .map_err(|error| format!("cannot start job #{job_id}: {error}"))?;
        if status != "Queued" {
            return Err(format!("cannot start job #{job_id} from {status}"));
        }
        transaction
            .execute(
                "UPDATE jobs SET status = 'Running' WHERE id = ?1",
                params![job_id],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO events (job_id, sequence, kind) VALUES (?1, 2, 'JobStarted')",
                params![job_id],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO runs (job_id, status) VALUES (?1, 'Running')",
                params![job_id],
            )
            .map_err(|error| error.to_string())?;
        let run_id = transaction.last_insert_rowid();
        transaction
            .execute(
                "INSERT INTO events (job_id, sequence, kind) VALUES (?1, 3, 'RunStarted')",
                params![job_id],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO steps (run_id, status) VALUES (?1, ?2)",
                params![run_id, if fail { "Failed" } else { "Succeeded" }],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO events (job_id, sequence, kind) VALUES (?1, 4, 'StepStarted')",
                params![job_id],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO events (job_id, sequence, kind) VALUES (?1, 5, ?2)",
                params![job_id, if fail { "StepFailed" } else { "StepSucceeded" }],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "UPDATE runs SET status = ?1 WHERE id = ?2",
                params![if fail { "Failed" } else { "Succeeded" }, run_id],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO events (job_id, sequence, kind) VALUES (?1, 6, ?2)",
                params![job_id, if fail { "RunFailed" } else { "RunSucceeded" }],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "UPDATE jobs SET status = ?1 WHERE id = ?2",
                params![if fail { "Failed" } else { "Succeeded" }, job_id],
            )
            .map_err(|error| error.to_string())?;
        transaction
            .execute(
                "INSERT INTO events (job_id, sequence, kind) VALUES (?1, 7, ?2)",
                params![job_id, if fail { "JobFailed" } else { "JobSucceeded" }],
            )
            .map_err(|error| error.to_string())?;
        transaction.commit().map_err(|error| error.to_string())?;
        Ok(run_id)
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
            "INSERT INTO execution_records (command, working_directory, exit_code, stdout_summary, stderr_summary, timed_out) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![record.command, record.working_directory, record.exit_code, record.stdout_summary, record.stderr_summary, record.timed_out],
        ).map_err(|error| error.to_string())?;
        Ok(())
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
            !allowed_prefixes
                .iter()
                .any(|prefix| path.starts_with(prefix))
        })
        .cloned()
}

pub fn changed_paths_since(repository: &Path, base_sha: &str) -> Result<Vec<String>, String> {
    let output = Command::new("git")
        .args(["diff", "--name-only", base_sha])
        .current_dir(repository)
        .output()
        .map_err(|error| format!("could not inspect Git diff: {error}"))?;
    if !output.status.success() {
        return Err(format!(
            "git diff failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter(|line| !line.is_empty())
        .map(str::to_owned)
        .collect())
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
        AllowedCommand::CargoTest => ("cargo", vec!["test".to_owned()], "cargo test".to_owned()),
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
        command: label,
        working_directory: repository.display().to_string(),
        exit_code: output.status.code().unwrap_or(-1),
        stdout_summary: String::from_utf8_lossy(&output.stdout).trim().to_owned(),
        stderr_summary: String::from_utf8_lossy(&output.stderr).trim().to_owned(),
        timed_out,
    })
}

pub fn usage() -> &'static str {
    "Usage:\n  reliable-coding-agent-runtime create <title> [--db PATH]\n  reliable-coding-agent-runtime list [--db PATH]\n  reliable-coding-agent-runtime run-status [--db PATH] --repo PATH\n  reliable-coding-agent-runtime history [--db PATH]"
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
