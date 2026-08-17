use rusqlite::{Connection, params};
use std::path::Path;
use std::process::Command;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TaskStatus {
    Queued,
    Running,
    Succeeded,
    Failed,
}

impl TaskStatus {
    fn as_str(&self) -> &'static str {
        match self {
            Self::Queued => "Queued",
            Self::Running => "Running",
            Self::Succeeded => "Succeeded",
            Self::Failed => "Failed",
        }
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
                ",
            )
            .map_err(|error| error.to_string())?;
        Ok(Self { connection })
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
                let status = match status.as_str() {
                    "Queued" => TaskStatus::Queued,
                    "Running" => TaskStatus::Running,
                    "Succeeded" => TaskStatus::Succeeded,
                    "Failed" => TaskStatus::Failed,
                    _ => TaskStatus::Failed,
                };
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

pub fn usage() -> &'static str {
    "Usage:\n  reliable-coding-agent-runtime create <title> [--db PATH]\n  reliable-coding-agent-runtime list [--db PATH]\n  reliable-coding-agent-runtime run-status [--db PATH] --repo PATH\n  reliable-coding-agent-runtime history [--db PATH]"
}
