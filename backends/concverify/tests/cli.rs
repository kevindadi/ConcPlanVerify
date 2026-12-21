use serde_json::{Value, json};
use std::{fs, process::Command};

#[test]
fn design_workflow() {
    let root = std::env::temp_dir().join(format!(
        "concverify-cli-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir(&root).unwrap();
    let program: Value = serde_json::from_str(include_str!("fixtures/abba.json")).unwrap();
    let ir = json!({"schema":"concverify-sync-ir/1","program":program,"locations":{},"sections":[],"facts":{"effects":{},"o1_purity":[],"o3_data_guards":[],"lock_across_await":[],"toctou_splits":[],"soundness_boundary":{"unsafe_free":true,"alias_complete":true,"color_complete":true,"unmodeled_ops":[]}}});
    fs::write(root.join("ir.json"), ir.to_string()).unwrap();
    fs::write(root.join("c.json"), include_str!("fixtures/deadlock.json")).unwrap();
    let run = |args: &str, code: i32| {
        let output = Command::new(env!("CARGO_BIN_EXE_concverify"))
            .current_dir(&root)
            .args(args.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(code),
            "{args}: {}",
            String::from_utf8_lossy(&output.stdout)
        );
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            result["verdict"],
            ["PASS", "FAIL", "ERROR", "UNKNOWN", "INVALID", "UNSUPPORTED"][code as usize]
        );
        result
    };
    run("validate-contract c.json", 0);
    run("explain-contract c.json", 0);
    run("check ir.json", 0);
    run("explore ir.json c.json --no-por", 1);
    let repaired = run("repair ir.json c.json", 0);
    let mut fixed = ir.clone();
    fixed["program"] = repaired["program"].clone();
    fs::write(root.join("fixed.json"), fixed.to_string()).unwrap();
    run("explore fixed.json c.json", 0);
    run(
        "verify-refinement --spec fixed.json --impl fixed.json --contract c.json",
        0,
    );
    run("codegen fixed.json --out anchor", 0);
    assert!(root.join("anchor/codegen.json").is_file());
    assert!(
        fs::read_to_string(root.join("anchor/src/main.rs"))
            .unwrap()
            .contains("#![forbid(unsafe_code)]")
    );
    let p = Command::new(env!("CARGO"))
        .current_dir(root.join("anchor"))
        .args(["check", "--offline"])
        .output()
        .unwrap();
    assert!(p.status.success(), "{}", String::from_utf8_lossy(&p.stderr));
    fs::remove_dir_all(root).unwrap();
}
