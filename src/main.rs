use reliable_coding_agent_runtime::{TaskStore, run_git_status, usage};
use std::env;
use std::path::Path;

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
    let store = TaskStore::open(&database)?;

    match command.as_str() {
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
