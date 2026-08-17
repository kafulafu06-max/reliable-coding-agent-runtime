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

#[test]
fn creates_a_task_from_the_supplied_title() {
    let stdout = run(&["create", "review", "parser"]);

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
