use reliable_coding_agent_runtime::{
    AllowedCommand, ApprovalEvidence, CommandRecord, DEFAULT_LEASE_TTL_MS, LlmCallRecord,
    TaskStore, changed_paths_since, run_allowed_command, run_git_status, usage,
    validate_changed_paths,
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

fn optional_option(arguments: &mut Vec<String>, option: &str) -> Result<Option<String>, String> {
    if arguments.iter().any(|argument| argument == option) {
        required_option(arguments, option).map(Some)
    } else {
        Ok(None)
    }
}

fn lease_ttl(ttl: Option<&str>) -> Result<i64, String> {
    ttl.map_or(Ok(DEFAULT_LEASE_TTL_MS), |value| parse(value, "lease TTL"))
}

fn parse<T: std::str::FromStr>(value: &str, name: &str) -> Result<T, String> {
    value
        .parse()
        .map_err(|_| format!("invalid {name}: {value}"))
}

fn no_extra_arguments(arguments: &[String], command: &str) -> Result<(), String> {
    if arguments.is_empty() {
        Ok(())
    } else {
        Err(format!("unexpected arguments for {command}"))
    }
}

fn parse_llm_call(arguments: &[String]) -> Result<LlmCallRecord, String> {
    let mut options = std::collections::HashMap::new();
    let mut pairs = arguments.chunks_exact(2);
    for pair in &mut pairs {
        if options.insert(pair[0].as_str(), pair[1].as_str()).is_some() {
            return Err(format!("duplicate option: {}", pair[0]));
        }
    }
    if !pairs.remainder().is_empty() {
        return Err("record-llm-call options require values".to_owned());
    }
    let error_kind = options
        .remove("--error-kind")
        .unwrap_or_default()
        .to_owned();
    let mut option = |flag| {
        options
            .remove(flag)
            .ok_or_else(|| format!("{flag} is required"))
    };
    let prompt_tokens: i64 = parse(option("--prompt-tokens")?, "--prompt-tokens")?;
    let completion_tokens: i64 = parse(option("--completion-tokens")?, "--completion-tokens")?;
    let total_tokens = prompt_tokens
        .checked_add(completion_tokens)
        .ok_or_else(|| "total token count overflow".to_owned())?;
    let call = LlmCallRecord {
        run_id: Some(parse(option("--run-id")?, "--run-id")?),
        step_id: Some(parse(option("--step-id")?, "--step-id")?),
        provider: option("--provider")?.to_owned(),
        model: option("--model")?.to_owned(),
        prompt_tokens,
        completion_tokens,
        total_tokens,
        ttft_ms: parse(option("--ttft-ms")?, "--ttft-ms")?,
        latency_ms: parse(option("--latency-ms")?, "--latency-ms")?,
        estimated_cost_usd: parse(option("--cost-usd")?, "--cost-usd")?,
        retry_count: parse(option("--retries")?, "--retries")?,
        fallback_used: parse(option("--fallback")?, "--fallback")?,
        status: option("--status")?.to_owned(),
        error_kind,
    };
    if !options.is_empty() {
        return Err("unknown option for record-llm-call".to_owned());
    }
    if [
        call.prompt_tokens,
        call.completion_tokens,
        call.ttft_ms,
        call.latency_ms,
        call.retry_count,
    ]
    .iter()
    .any(|value| *value < 0)
    {
        return Err("token counts, timings, and retries must be nonnegative".to_owned());
    }
    Ok(call)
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
            let mut allowed_prefixes = Vec::new();
            while arguments.iter().any(|argument| argument == "--allow") {
                allowed_prefixes.push(required_option(&mut arguments, "--allow")?);
            }
            no_extra_arguments(&arguments, "check-scope")?;
            let paths = changed_paths_since(Path::new(&repository), &base_sha)?;
            if let Some(path) = validate_changed_paths(&paths, &allowed_prefixes) {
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
            let mut output = format!(
                "{} exit_code={} timed_out={}",
                record.command, record.exit_code, record.timed_out
            );
            if !record.stdout_summary.is_empty() {
                output.push('\n');
                output.push_str(&record.stdout_summary);
            }
            Ok(output)
        }
        "create-job" => {
            if arguments.is_empty() {
                return Err("create-job requires a title".to_owned());
            }
            let id = store.create_job(&arguments.join(" "))?;
            Ok(format!("Created job #{id}"))
        }
        "trace" => {
            let [job_id] = arguments.as_slice() else {
                return Err("trace requires a job id".to_owned());
            };
            store.job_trace_json(parse(job_id, "job id")?)
        }
        "begin-run" => {
            let pid = optional_option(&mut arguments, "--worker-pid")?;
            let ttl = optional_option(&mut arguments, "--lease-ttl-ms")?;
            let lease_id = optional_option(&mut arguments, "--lease-id")?;
            let [job_id] = arguments.as_slice() else {
                return Err(
                    "begin-run requires a job id and accepts optional lease flags".to_owned(),
                );
            };
            let job_id = parse(job_id, "job id")?;
            if let Some(pid) = pid {
                let lease = store.begin_run_with_lease(
                    job_id,
                    parse(&pid, "worker PID")?,
                    lease_ttl(ttl.as_deref())?,
                    lease_id.as_deref(),
                )?;
                Ok(format!(
                    "run_id={} step_id={} lease_id={} lease_expires_at={}",
                    lease.run_id, lease.step_id, lease.lease_id, lease.lease_expires_at
                ))
            } else {
                if ttl.is_some() || lease_id.is_some() {
                    return Err("lease flags require --worker-pid".to_owned());
                }
                let (run_id, step_id) = store.begin_run(job_id)?;
                Ok(format!("run_id={run_id} step_id={step_id}"))
            }
        }
        "heartbeat" => {
            let lease_id = required_option(&mut arguments, "--lease-id")?;
            let ttl = optional_option(&mut arguments, "--lease-ttl-ms")?;
            let [run_id] = arguments.as_slice() else {
                return Err("heartbeat requires a run id".to_owned());
            };
            let run_id = parse(run_id, "run id")?;
            let expires_at = store.renew_lease(run_id, &lease_id, lease_ttl(ttl.as_deref())?)?;
            Ok(format!("run_id={run_id} lease_expires_at={expires_at}"))
        }
        "finish-run" => {
            let lease_id = optional_option(&mut arguments, "--lease-id")?;
            let [job_id, run_id, step_id, outcome] = arguments.as_slice() else {
                return Err("finish-run requires job, run, and step ids and an outcome".to_owned());
            };
            let succeeded = match outcome.as_str() {
                "--succeeded" => true,
                "--failed" => false,
                _ => return Err("finish-run requires --succeeded or --failed".to_owned()),
            };
            store.finish_run_with_lease(
                parse(job_id, "job id")?,
                parse(run_id, "run id")?,
                parse(step_id, "step id")?,
                lease_id.as_deref(),
                succeeded,
            )?;
            Ok(format!(
                "Run #{run_id} {}",
                if succeeded { "succeeded" } else { "failed" }
            ))
        }
        "reconcile" => {
            let force = match arguments.as_slice() {
                [] => false,
                [flag] if flag == "--force" => true,
                _ => return Err("reconcile accepts only --force".to_owned()),
            };
            let runs = store.reconcile_stale_runs(None, force)?;
            Ok(format!(
                "Reconciled {} run(s): {}",
                runs.len(),
                runs.iter()
                    .map(i64::to_string)
                    .collect::<Vec<_>>()
                    .join(",")
            ))
        }
        "record-llm-call" => {
            let id = store.record_llm_call(&parse_llm_call(&arguments)?)?;
            Ok(format!("Recorded LLM call #{id}"))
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
