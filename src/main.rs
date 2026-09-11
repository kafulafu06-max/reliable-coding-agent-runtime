use reliable_coding_agent_runtime::{
    AllowedCommand, ApprovalEvidence, CommandRecord, TaskStore, changed_paths_since,
    run_allowed_command, run_git_status, usage, validate_changed_paths,
};
use std::env;
use std::path::Path;
use std::time::Duration;

fn database_path(arguments: &mut Vec<String>) -> Result<String, String> {
    if let Some(position) = arguments.iter().position(|argument| argument == "--db") {
        if position + 1 >= arguments.len() {
            return Err("--db requires a path".to_owned());
        }
        arguments.remove(position);
        return Ok(arguments.remove(position));
    }
    Ok("runtime.sqlite".to_owned())
}

fn required_option(arguments: &mut Vec<String>, option: &str) -> Result<String, String> {
    let position = arguments
        .iter()
        .position(|argument| argument == option)
        .ok_or_else(|| format!("{option} is required"))?;
    if position + 1 >= arguments.len() {
        return Err(format!("{option} requires a value"));
    }
    arguments.remove(position);
    Ok(arguments.remove(position))
}

fn execute() -> Result<String, String> {
    let mut arguments: Vec<String> = env::args().skip(1).collect();
    if arguments.is_empty() {
        return Ok(usage().to_owned());
    }
    let command = arguments.remove(0);
    let database = database_path(&mut arguments)?;
    let mut store = TaskStore::open(&database)?;

    match command.as_str() {
        "prepare-approval" => {
            let repository = required_option(&mut arguments, "--repo")?;
            let base_sha = required_option(&mut arguments, "--base")?;
            let allowed_prefix = required_option(&mut arguments, "--allow")?;
            if !arguments.is_empty() {
                return Err(
                    "prepare-approval accepts only --repo PATH --base SHA --allow PREFIX"
                        .to_owned(),
                );
            }
            let paths = changed_paths_since(Path::new(&repository), &base_sha)?;
            if let Some(path) = validate_changed_paths(&paths, &[allowed_prefix]) {
                return Err(format!("scope violation: {path}"));
            }
            let test = run_allowed_command(
                Path::new(&repository),
                AllowedCommand::CargoTest,
                Duration::from_secs(30),
            )?;
            store.record_execution(&test)?;
            store.record_approval_evidence(&ApprovalEvidence {
                diff_summary: paths.join(","),
                test_summary: format!("exit_code={} timed_out={}", test.exit_code, test.timed_out),
            })?;
            Ok(
                "ApprovalRequired: diff and test evidence recorded; no approval action was taken"
                    .to_owned(),
            )
        }
        "approvals" => Ok(store
            .list_approval_evidence()?
            .iter()
            .map(|evidence| {
                format!(
                    "ApprovalRequired diff={} test={}",
                    evidence.diff_summary, evidence.test_summary
                )
            })
            .collect::<Vec<_>>()
            .join("\n")),
        "check-scope" => {
            let repository = required_option(&mut arguments, "--repo")?;
            let base_sha = required_option(&mut arguments, "--base")?;
            let allowed_prefix = required_option(&mut arguments, "--allow")?;
            if !arguments.is_empty() {
                return Err(
                    "check-scope accepts only --repo PATH --base SHA --allow PREFIX".to_owned(),
                );
            }
            let paths = changed_paths_since(Path::new(&repository), &base_sha)?;
            if let Some(path) = validate_changed_paths(&paths, &[allowed_prefix]) {
                return Err(format!("scope violation: {path}"));
            }
            let summary = paths.join(",");
            store.record_command(&CommandRecord {
                command: "git diff --name-only".to_owned(),
                exit_code: 0,
                output_summary: format!("base={base_sha} paths={summary}"),
            })?;
            Ok(format!("Scope accepted: {summary}"))
        }
        "controlled-status" => {
            let repository = required_option(&mut arguments, "--repo")?;
            if !arguments.is_empty() {
                return Err("controlled-status accepts only --repo PATH".to_owned());
            }
            let record = run_allowed_command(
                Path::new(&repository),
                AllowedCommand::GitStatusShort,
                Duration::from_secs(30),
            )?;
            store.record_execution(&record)?;
            store.record_command(&CommandRecord {
                command: record.command.clone(),
                exit_code: record.exit_code,
                output_summary: format!(
                    "cwd={} timed_out={} stdout: {} stderr: {}",
                    record.working_directory,
                    record.timed_out,
                    record.stdout_summary,
                    record.stderr_summary
                ),
            })?;
            Ok(format!(
                "{} exit_code={} timed_out={}",
                record.command, record.exit_code, record.timed_out
            ))
        }
        "create-job" => {
            if arguments.is_empty() {
                return Err("create-job requires a title".to_owned());
            }
            let id = store.create_job(&arguments.join(" "))?;
            Ok(format!("Created job #{id}"))
        }
        "start-run" => {
            let id = arguments
                .first()
                .ok_or_else(|| "start-run requires a job id".to_owned())?
                .parse::<i64>()
                .map_err(|_| "job id must be an integer".to_owned())?;
            let fail = arguments
                .get(1)
                .is_some_and(|argument| argument == "--fail");
            if arguments.len() != 1 && !(arguments.len() == 2 && fail) {
                return Err("start-run accepts a job id and optional --fail".to_owned());
            }
            let run_id = store.start_run_demo(id, fail)?;
            Ok(format!(
                "Run #{run_id} {}",
                if fail { "failed" } else { "succeeded" }
            ))
        }
        "events" => {
            let id = arguments
                .first()
                .ok_or_else(|| "events requires a job id".to_owned())?
                .parse::<i64>()
                .map_err(|_| "job id must be an integer".to_owned())?;
            Ok(store
                .list_job_events(id)?
                .iter()
                .map(|event| format!("{} {}", event.sequence, event.kind))
                .collect::<Vec<_>>()
                .join("\n"))
        }
        "create" => {
            if arguments.is_empty() {
                return Err("create requires a task title".to_owned());
            }
            let task = store.create_task(&arguments.join(" "))?;
            Ok(format!(
                "Created task #{}: {} [{}]",
                task.id, task.title, "Queued"
            ))
        }
        "list" => {
            let tasks = store.list_tasks()?;
            if tasks.is_empty() {
                return Ok("No tasks recorded.".to_owned());
            }
            Ok(tasks
                .iter()
                .map(|task| format!("#{} {} [{}]", task.id, task.title, "Queued"))
                .collect::<Vec<_>>()
                .join("\n"))
        }
        "run-status" => {
            let repository = required_option(&mut arguments, "--repo")?;
            if !arguments.is_empty() {
                return Err("run-status accepts only --repo PATH".to_owned());
            }
            let record = run_git_status(Path::new(&repository))?;
            store.record_command(&record)?;
            let state = if record.exit_code == 0 {
                "succeeded"
            } else {
                "failed"
            };
            Ok(format!(
                "Command {state}: git status exit_code={}",
                record.exit_code
            ))
        }
        "history" => Ok(store
            .list_command_records()?
            .iter()
            .map(|record| {
                format!(
                    "{} exit_code={} {}",
                    record.command, record.exit_code, record.output_summary
                )
            })
            .collect::<Vec<_>>()
            .join("\n")),
        "run" => Err("command is not allowed; only git status can be executed".to_owned()),
        _ => Err(format!("unknown command: {command}\n{}", usage())),
    }
}

fn main() {
    match execute() {
        Ok(output) => println!("{output}"),
        Err(error) => {
            eprintln!("{error}");
            std::process::exit(2);
        }
    }
}
