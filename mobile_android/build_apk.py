"""Deterministic native Android APK builder using official Android SDK 34 tools (no Gradle needed)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

from PIL import Image, ImageDraw, ImageFont

PROJ_DIR = Path(__file__).resolve().parent
APP_ROOT = PROJ_DIR.parent
OUT_APK = APP_ROOT / "AI员工群手机端.apk"
BUILD_DIR = Path(tempfile.gettempdir()) / "aiteam_apk_build"
KEYSTORE = Path(os.environ.get("AITEAM_KEYSTORE", str(PROJ_DIR / "release_keystore.jks")))
KEY_ALIAS = os.environ.get("AITEAM_KEY_ALIAS", "aiteam_release")
KEY_PASS = os.environ.get("AITEAM_KEY_PASS", "aiteam_dev_keystore")


def find_java_home() -> Path:
    p = subprocess.run(
        ["java", "-XshowSettings:properties", "-version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    for ln in ((p.stderr or "") + "\n" + (p.stdout or "")).splitlines():
        if "java.home =" in ln:
            return Path(ln.split("=", 1)[1].strip())
    raise RuntimeError("无法定位 JAVA_HOME")


def find_android_sdk() -> Path:
    for cand in [
        os.environ.get("ANDROID_HOME"),
        os.environ.get("ANDROID_SDK_ROOT"),
        os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk"),
    ]:
        if cand and (Path(cand) / "platforms" / "android-34" / "android.jar").is_file():
            return Path(cand)
    raise RuntimeError("未找到 Android SDK 34，请检查 %LOCALAPPDATA%\\Android\\Sdk")


def generate_launcher_icons() -> None:
    """Generate crisp Android mipmap launcher icons from assets/app_icon.png."""
    densities = {
        "mipmap-mdpi": 48,
        "mipmap-hdpi": 72,
        "mipmap-xhdpi": 96,
        "mipmap-xxhdpi": 144,
        "mipmap-xxxhdpi": 192,
    }
    brand_src = APP_ROOT / "assets" / "app_icon.png"
    src_img = Image.open(brand_src).convert("RGBA") if brand_src.is_file() else None
    for folder, sz in densities.items():
        d = PROJ_DIR / "res" / folder
        d.mkdir(parents=True, exist_ok=True)
        if src_img is not None:
            final = src_img.resize((sz, sz), Image.Resampling.LANCZOS)
            final.save(d / "ic_launcher.png", optimize=True)
            continue
        ss = 2
        w = sz * ss
        img = Image.new("RGBA", (w, w), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((0, 0, w - 1, w - 1), radius=round(w * 0.22), fill=(7, 193, 96, 255))
        img.resize((sz, sz), Image.Resampling.LANCZOS).save(d / "ic_launcher.png")


def run_step(name: str, cmd: list[str], env: dict[str, str] | None = None) -> None:
    print(f"[{name}] {' '.join(str(x) for x in cmd[:6])} ...", flush=True)
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("STDOUT:", r.stdout[-2000:], flush=True)
        print("STDERR:", r.stderr[-2000:], flush=True)
        raise RuntimeError(f"步骤 {name} 失败 (rc={r.returncode})")
    if r.stdout.strip():
        print("  ", r.stdout.strip()[:300], flush=True)


def find_build_tools(sdk: Path) -> Path:
    bt_root = sdk / "build-tools"
    cands = sorted([p for p in bt_root.iterdir() if p.is_dir() and (p / "aapt2.exe").is_file()], reverse=True)
    if not cands:
        raise RuntimeError(f"未在 {bt_root} 找到可用的 Android build-tools")
    return cands[0]


def main() -> None:
    java_home = find_java_home()
    sdk = find_android_sdk()
    bt = find_build_tools(sdk)
    print(f"USING_BUILD_TOOLS: {bt.name}", flush=True)
    android_jar = sdk / "platforms" / "android-34" / "android.jar"
    zxing_candidates = [
        Path(os.environ["ZXING_CORE_JAR"]) if os.environ.get("ZXING_CORE_JAR") else None,
        PROJ_DIR / "libs" / "zxing-core-3.5.3.jar",
        sdk / "libs" / "zxing-core-3.5.3.jar",
    ]
    zxing_jar = next((p for p in zxing_candidates if p is not None and p.is_file()), None)
    if zxing_jar is None:
        raise RuntimeError(
            "未找到 zxing-core-3.5.3.jar，请放置到 mobile_android/libs/ 或 %ANDROID_HOME%/libs/，"
            "或通过环境变量 ZXING_CORE_JAR 指定路径。"
        )

    env = os.environ.copy()
    env["JAVA_HOME"] = str(java_home)
    env["PATH"] = f"{java_home / 'bin'};{env.get('PATH', '')}"

    generate_launcher_icons()

    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    stage_res = BUILD_DIR / "res"
    stage_assets = BUILD_DIR / "assets"
    stage_src = BUILD_DIR / "src"
    stage_manifest = BUILD_DIR / "AndroidManifest.xml"
    shutil.copytree(PROJ_DIR / "res", stage_res)
    shutil.copytree(PROJ_DIR / "assets", stage_assets)
    shutil.copytree(PROJ_DIR / "src", stage_src)
    shutil.copy2(PROJ_DIR / "AndroidManifest.xml", stage_manifest)

    (BUILD_DIR / "res_flat").mkdir(parents=True)
    (BUILD_DIR / "gen").mkdir(parents=True)
    (BUILD_DIR / "classes").mkdir(parents=True)
    (BUILD_DIR / "dex").mkdir(parents=True)

    # 1. aapt2 compile resources (uses pure-ASCII staging path for Windows aapt2 compatibility)
    res_zip = BUILD_DIR / "res_flat" / "compiled_res.zip"
    run_step("aapt2-compile", [str(bt / "aapt2.exe"), "compile", "--dir", str(stage_res), "-o", str(res_zip)], env)

    # 2. aapt2 link -> base APK + R.java (also packs assets/!)
    base_apk = BUILD_DIR / "base.apk"
    run_step(
        "aapt2-link",
        [
            str(bt / "aapt2.exe"),
            "link",
            "-I", str(android_jar),
            "--manifest", str(stage_manifest),
            "-A", str(stage_assets),
            "--java", str(BUILD_DIR / "gen"),
            "--min-sdk-version", "26",
            "--target-sdk-version", "34",
            "--version-code", "8",
            "--version-name", "1.2.0",
            "-o", str(base_apk),
            str(res_zip),
        ],
        env,
    )

    # 3. javac compile Java sources + generated R.java (Java 8 bytecode -> cleanest d8 compatibility)
    java_files = [str(p) for p in stage_src.rglob("*.java")] + [
        str(p) for p in (BUILD_DIR / "gen").rglob("*.java")
    ]
    javac_bin = str(java_home / "bin" / "javac.exe")
    run_step(
        "javac",
        [
            javac_bin,
            "--release", "8",
            "-encoding", "UTF-8",
            "-classpath", f"{android_jar};{zxing_jar}",
            "-d", str(BUILD_DIR / "classes"),
            *java_files,
        ],
        env,
    )

    # 4. Pack app classes + clean zxing classes (strip module-info / multi-release entries) and run d8
    app_jar = BUILD_DIR / "app_classes.jar"
    with zipfile.ZipFile(app_jar, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for cf in sorted((BUILD_DIR / "classes").rglob("*.class")):
            zf.write(cf, arcname=cf.relative_to(BUILD_DIR / "classes").as_posix())

    clean_zxing = BUILD_DIR / "zxing_clean.jar"
    with zipfile.ZipFile(zxing_jar, "r") as zin, zipfile.ZipFile(clean_zxing, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            nm = info.filename
            if nm.endswith(".class") and not nm.startswith("META-INF/") and not nm.endswith("module-info.class"):
                zout.writestr(nm, zin.read(nm))

    run_step(
        "d8",
        [
            "cmd.exe", "/c", str(bt / "d8.bat"),
            "--min-api", "26",
            "--lib", str(android_jar),
            "--output", str(BUILD_DIR / "dex"),
            str(app_jar),
            str(clean_zxing),
        ],
        env,
    )

    # 5. Merge classes.dex into base.apk
    unsigned_apk = BUILD_DIR / "unsigned.apk"
    shutil.copy2(base_apk, unsigned_apk)
    with zipfile.ZipFile(unsigned_apk, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        for dex_f in sorted((BUILD_DIR / "dex").glob("*.dex")):
            zf.write(dex_f, arcname=dex_f.name)

    # 6. zipalign
    aligned_apk = BUILD_DIR / "aligned.apk"
    run_step("zipalign", [str(bt / "zipalign.exe"), "-f", "-p", "4", str(unsigned_apk), str(aligned_apk)], env)

    # 7. Ensure persistent signing keystore exists (ASCII copy for keytool/apksigner)
    stage_ks = BUILD_DIR / "release_keystore.jks"
    if KEYSTORE.is_file():
        shutil.copy2(KEYSTORE, stage_ks)
    else:
        keytool_bin = str(java_home / "bin" / "keytool.exe")
        run_step(
            "keytool",
            [
                keytool_bin, "-genkeypair", "-v",
                "-keystore", str(stage_ks),
                "-storepass", KEY_PASS,
                "-keypass", KEY_PASS,
                "-alias", KEY_ALIAS,
                "-keyalg", "RSA",
                "-keysize", "2048",
                "-validity", "10000",
                "-dname", "CN=AITeamWorkbench, OU=Mobile, O=Local, L=Beijing, S=BJ, C=CN",
            ],
            env,
        )
        shutil.copy2(stage_ks, KEYSTORE)

    # 8. Sign APK (V1 + V2 + V3) & verify!
    signed_stage = BUILD_DIR / "signed.apk"
    run_step(
        "apksigner-sign",
        [
            "cmd.exe", "/c", str(bt / "apksigner.bat"), "sign",
            "--ks", str(stage_ks),
            "--ks-key-alias", KEY_ALIAS,
            "--ks-pass", f"pass:{KEY_PASS}",
            "--key-pass", f"pass:{KEY_PASS}",
            "--out", str(signed_stage),
            str(aligned_apk),
        ],
        env,
    )
    run_step(
        "apksigner-verify",
        ["cmd.exe", "/c", str(bt / "apksigner.bat"), "verify", "--verbose", str(signed_stage)],
        env,
    )
    shutil.copy2(signed_stage, OUT_APK)
    idsig = OUT_APK.with_suffix(".apk.idsig")
    if idsig.is_file():
        idsig.unlink()

    print(f"APK_BUILT_OK: {OUT_APK} ({OUT_APK.stat().st_size / 1024:.1f} KB)", flush=True)


if __name__ == "__main__":
    main()
