use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

fn find_rc_exe() -> Option<PathBuf> {
    if let Ok(path_var) = env::var("PATH") {
        for dir in env::split_paths(&path_var) {
            let cand = dir.join("rc.exe");
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    let kits = Path::new(r"C:\Program Files (x86)\Windows Kits\10\bin");
    if let Ok(rd) = fs::read_dir(kits) {
        let mut versions: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect();
        versions.sort();
        versions.reverse();
        for v in versions {
            let cand = v.join("x64").join("rc.exe");
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    None
}

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=assets/app_icon.ico");

    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }

    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let ico_src = manifest_dir.join("assets").join("app_icon.ico");
    if !ico_src.is_file() {
        println!("cargo:warning=assets/app_icon.ico not found; building without embedded icon");
        return;
    }

    let Some(rc_exe) = find_rc_exe() else {
        println!("cargo:warning=Windows SDK rc.exe not found; building without embedded icon");
        return;
    };

    // Compile .rc in a pure-ASCII temp directory so rc.exe never chokes on non-ASCII paths.
    let work_dir = env::temp_dir().join("aiteam_rc_build");
    let _ = fs::create_dir_all(&work_dir);
    let ico_tmp = work_dir.join("app_icon.ico");
    let rc_file = work_dir.join("app.rc");
    let res_tmp = work_dir.join("app.res");
    fs::copy(&ico_src, &ico_tmp).expect("copy app_icon.ico to temp");

    let rc_content = r#"1 ICON "app_icon.ico"

1 VERSIONINFO
FILEVERSION 2,0,0,0
PRODUCTVERSION 2,0,0,0
FILEFLAGSMASK 0x3fL
FILEFLAGS 0x0L
FILEOS 0x40004L
FILETYPE 0x1L
FILESUBTYPE 0x0L
BEGIN
    BLOCK "StringFileInfo"
    BEGIN
        BLOCK "080404b0"
        BEGIN
            VALUE "FileDescription", "AI Team Workbench\0"
            VALUE "ProductName", "AI Team Workbench\0"
            VALUE "OriginalFilename", "AI员工群.exe\0"
            VALUE "FileVersion", "2.0.0\0"
            VALUE "ProductVersion", "2.0.0\0"
        END
    END
    BLOCK "VarFileInfo"
    BEGIN
        VALUE "Translation", 0x0804, 1200
    END
END
"#;
    // Write UTF-8 with BOM or /c 65001 so rc.exe parses Chinese OriginalFilename cleanly.
    fs::write(&rc_file, rc_content).expect("write app.rc");

    let status = Command::new(&rc_exe)
        .args(["/nologo", "/c", "65001", "/fo"])
        .arg(&res_tmp)
        .arg(&rc_file)
        .current_dir(&work_dir)
        .status()
        .expect("invoke rc.exe");
    assert!(status.success(), "rc.exe failed to compile app.rc");

    let out_dir = PathBuf::from(env::var("OUT_DIR").unwrap());
    let res_final = out_dir.join("app.res");
    fs::copy(&res_tmp, &res_final).expect("copy compiled app.res to OUT_DIR");

    println!("cargo:rustc-link-arg-bin=team-native={}", res_final.display());
}
