use std::process::Command;

fn run(args: &[&str]) -> String {
    let output = Command::new(env!("CARGO_BIN_EXE_reliable-coding-agent-runtime"))
        .args(args)
        .output()
        .expect("CLI should run");

    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8(output.stdout).expect("stdout should be UTF-8")
}

fn run_with_status(args: &[&str]) -> (bool, String, String) {
    let output = Command::new(env!("CARGO_BIN_EXE_reliable-coding-agent-runtime"))
        .args(args)
        .output()
        .expect("CLI should run");

    (
        output.status.success(),
        String::from_utf8(output.stdout).expect("stdout should be UTF-8"),
        String::from_utf8(output.stderr).expect("stderr should be UTF-8"),
    )
}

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

fn temporary_git_repository(name: &str) -> std::path::PathBuf {
    let path = std::env::temp_dir().join(format!("reliable-runtime-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&path);
    std::fs::create_dir_all(path.join("src")).unwrap();
    std::fs::write(path.join("src/allowed.rs"), "initial\n").unwrap();
    std::fs::write(path.join("config.txt"), "initial\n").unwrap();
    Command::new("git")
        .args(["init", "-q"])
        .current_dir(&path)
        .status()
        .unwrap();
    Command::new("git")
        .args(["config", "user.email", "test@example.com"])
        .current_dir(&path)
        .status()
        .unwrap();
    Command::new("git")
        .args(["config", "user.name", "Test"])
        .current_dir(&path)
        .status()
        .unwrap();
    Command::new("git")
        .args(["add", "."])
        .current_dir(&path)
        .status()
        .unwrap();
    Command::new("git")
        .args(["commit", "-qm", "initial"])
        .current_dir(&path)
        .status()
        .unwrap();
    path
}

#[test]
fn creates_a_task_from_the_supplied_title() {
    let directory = std::path::PathBuf::from(temporary_database("default-db")).with_extension("");
    std::fs::create_dir(&directory).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_reliable-coding-agent-runtime"))
        .args(["create", "review", "parser"])
        .current_dir(&directory)
        .output();
    std::fs::remove_dir_all(&directory).unwrap();

    let output = output.expect("CLI should run");
    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8(output.stdout).expect("stdout should be UTF-8");

    assert!(stdout.contains("Created task"));
    assert!(stdout.contains("review parser"));
    assert!(stdout.contains("Queued"));
}

#[test]
fn explains_usage_when_no_command_is_supplied() {
    let stdout = run(&[]);

    assert!(stdout.contains("Usage:"));
    assert!(stdout.contains("create <title>"));
}

#[test]
fn persists_created_tasks_and_lists_their_queued_status() {
    let db = temporary_database("tasks");
    let create = run(&["create", "--db", &db, "persist", "this", "task"]);
    assert!(create.contains("Created task"));

    let listed = run(&["list", "--db", &db]);
    assert!(listed.contains("persist this task"));
    assert!(listed.contains("Queued"));
}

#[test]
fn records_the_exit_code_and_output_of_allowed_git_status() {
    let db = temporary_database("commands");
    let repo = std::env::current_dir().expect("current directory");
    let result = run(&[
        "run-status",
        "--db",
        &db,
        "--repo",
        repo.to_str().expect("UTF-8 path"),
    ]);
    assert!(result.contains("Command succeeded"));
    assert!(result.contains("exit_code=0"));

    let history = run(&["history", "--db", &db]);
    assert!(history.contains("git status"));
    assert!(history.contains("exit_code=0"));
}

#[test]
fn rejects_commands_outside_the_allowlist() {
    let db = temporary_database("rejected");
    let (success, _stdout, stderr) = run_with_status(&["run", "--db", &db, "rm"]);

    assert!(!success);
    assert!(stderr.contains("not allowed"));
}

#[test]
fn records_a_successful_job_run_as_an_ordered_event_ledger() {
    let db = temporary_database("job-ledger");
    let created = run(&["create-job", "--db", &db, "verify", "parser"]);
    assert!(created.contains("Created job #1"));

    let started = run(&["start-run", "--db", &db, "1"]);
    assert!(started.contains("Run #1 succeeded"));

    let events = run(&["events", "--db", &db, "1"]);
    assert!(events.contains("1 JobCreated"));
    assert!(events.contains("2 JobStarted"));
    assert!(events.contains("3 RunStarted"));
    assert!(events.contains("7 JobSucceeded"));
}

#[test]
fn rejects_a_duplicate_run_without_adding_events() {
    let db = temporary_database("duplicate-run");
    run(&["create-job", "--db", &db, "verify", "parser"]);
    run(&["start-run", "--db", &db, "1"]);
    let before = run(&["events", "--db", &db, "1"]);

    let (success, _stdout, stderr) = run_with_status(&["start-run", "--db", &db, "1"]);
    assert!(!success);
    assert!(stderr.contains("cannot start"));
    assert_eq!(run(&["events", "--db", &db, "1"]), before);
}

#[test]
fn failed_run_records_step_run_and_job_failure_events() {
    let db = temporary_database("failed-run");
    run(&["create-job", "--db", &db, "verify", "parser"]);
    let output = run(&["start-run", "--db", &db, "1", "--fail"]);
    assert!(output.contains("failed"));
    let events = run(&["events", "--db", &db, "1"]);
    assert!(events.contains("StepFailed"));
    assert!(events.contains("RunFailed"));
    assert!(events.contains("JobFailed"));
}

#[test]
fn controlled_status_persists_execution_evidence() {
    let db = temporary_database("controlled-status");
    let repo = std::env::current_dir().unwrap();
    let output = run(&[
        "controlled-status",
        "--db",
        &db,
        "--repo",
        repo.to_str().unwrap(),
    ]);

    assert!(output.contains("git status --short"));
    let history = run(&["history", "--db", &db]);
    assert!(history.contains("git status --short"));
}

#[test]
fn scope_check_rejects_a_path_outside_the_allowlist() {
    let db = temporary_database("scope");
    let repo = temporary_git_repository("scope");
    std::fs::write(repo.join("config.txt"), "outside scope\n").unwrap();
    let (success, _stdout, stderr) = run_with_status(&[
        "check-scope",
        "--db",
        &db,
        "--repo",
        repo.to_str().unwrap(),
        "--base",
        "HEAD",
        "--allow",
        "src/",
    ]);

    assert!(!success);
    assert!(stderr.contains("scope violation: config.txt"));
}

#[test]
fn scope_check_accepts_an_allowed_path_and_records_the_diff() {
    let db = temporary_database("scope-accepted");
    let repo = temporary_git_repository("scope-accepted");
    std::fs::write(repo.join("src/allowed.rs"), "changed\n").unwrap();
    let output = run(&[
        "check-scope",
        "--db",
        &db,
        "--repo",
        repo.to_str().unwrap(),
        "--base",
        "HEAD",
        "--allow",
        "src/",
    ]);

    assert!(output.contains("Scope accepted: src/allowed.rs"));
    assert!(run(&["history", "--db", &db]).contains("src/allowed.rs"));
}

#[test]
fn prepare_approval_records_diff_and_test_evidence_without_approving() {
    let db = temporary_database("approval");
    let repo = temporary_git_repository("approval");
    std::fs::write(repo.join("src/allowed.rs"), "changed\n").unwrap();
    let output = run(&[
        "prepare-approval",
        "--db",
        &db,
        "--repo",
        repo.to_str().unwrap(),
        "--base",
        "HEAD",
        "--allow",
        "src/",
    ]);

    assert!(output.contains("ApprovalRequired"));
    assert!(run(&["approvals", "--db", &db]).contains("src/allowed.rs"));
}
