fn main() {
    let o = std::process::Command::new(std::env::var_os("RUSTC").unwrap())
        .args(["--print", "sysroot"])
        .output()
        .unwrap();
    assert!(o.status.success());
    println!(
        "cargo:rustc-env=SYSROOT={}",
        String::from_utf8(o.stdout).unwrap().trim()
    );
}
