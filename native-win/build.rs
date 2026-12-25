use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=../windows/assets/MeetNote.ico");

    let target_os = env::var("CARGO_CFG_TARGET_OS").unwrap_or_default();
    if target_os != "windows" {
        return;
    }

    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR"));
    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR"));
    let ico_path = manifest_dir.join("../windows/assets/MeetNote.ico");

    if !ico_path.exists() {
        panic!(
            "Missing Windows application icon at {}. Ensure windows/assets/MeetNote.ico exists before building.",
            ico_path.display()
        );
    }

    // Copy icon into OUT_DIR so windres path has no relative traversal or escaping quirks.
    let staged_ico = out_dir.join("MeetNote.ico");
    fs::copy(&ico_path, &staged_ico).expect("copy MeetNote.ico to OUT_DIR");

    // Generate DPI-aware (PerMonitorV2) & Common Controls v6 Windows application manifest.
    let manifest_xml = r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0" xmlns:asmv3="urn:schemas-microsoft-com:asm.v3">
  <assemblyIdentity version="1.0.0.0" processorArchitecture="amd64" name="MeetNote.Desktop.App" type="win32"/>
  <description>MeetNote 腾讯会议本机录屏与智能纪要助手</description>
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">
    <security>
      <requestedPrivileges>
        <requestedExecutionLevel level="asInvoker" uiAccess="false"/>
      </requestedPrivileges>
    </security>
  </trustInfo>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1">
    <application>
      <supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/>
    </application>
  </compatibility>
  <asmv3:application>
    <asmv3:windowsSettings>
      <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true/PM</dpiAware>
      <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2, PerMonitor</dpiAwareness>
    </asmv3:windowsSettings>
  </asmv3:application>
</assembly>
"#;
    let manifest_path = out_dir.join("MeetNote.manifest");
    fs::write(&manifest_path, manifest_xml).expect("write MeetNote.manifest");

    // Resource script: Icon ID 1 (default app & tray icon), Manifest ID 1, and VS_VERSION_INFO 1.0.0.0.
    let rc_content = r#"#pragma code_page(65001)
1 ICON "MeetNote.ico"
1 24 "MeetNote.manifest"

1 VERSIONINFO
FILEVERSION 1,0,0,0
PRODUCTVERSION 1,0,0,0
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
      VALUE "CompanyName", "MeetNote"
      VALUE "FileDescription", "MeetNote 腾讯会议本机录屏与纪要助手"
      VALUE "FileVersion", "1.0.0.0"
      VALUE "InternalName", "MeetNote"
      VALUE "LegalCopyright", "Copyright (c) MeetNote"
      VALUE "OriginalFilename", "MeetNote.exe"
      VALUE "ProductName", "MeetNote"
      VALUE "ProductVersion", "1.0.0"
    END
    BLOCK "040904b0"
    BEGIN
      VALUE "CompanyName", "MeetNote"
      VALUE "FileDescription", "MeetNote Meeting Recorder & Minutes Assistant"
      VALUE "FileVersion", "1.0.0.0"
      VALUE "InternalName", "MeetNote"
      VALUE "LegalCopyright", "Copyright (c) MeetNote"
      VALUE "OriginalFilename", "MeetNote.exe"
      VALUE "ProductName", "MeetNote"
      VALUE "ProductVersion", "1.0.0"
    END
  END
  BLOCK "VarFileInfo"
  BEGIN
    VALUE "Translation", 0x0804, 1200, 0x0409, 1200
  END
END
"#;

    let rc_path = out_dir.join("MeetNote.rc");
    let res_obj = out_dir.join("MeetNote_res.o");
    fs::write(&rc_path, rc_content).expect("write MeetNote.rc");

    let windres = env::var("WINDRES").unwrap_or_else(|_| "x86_64-w64-mingw32-windres".to_string());
    let status = Command::new(&windres)
        .current_dir(&out_dir)
        .args([
            "-I",
            ".",
            "-i",
            "MeetNote.rc",
            "-O",
            "coff",
            "-F",
            "pe-x86-64",
            "-o",
            "MeetNote_res.o",
        ])
        .status()
        .unwrap_or_else(|e| panic!("failed to invoke {}: {}", windres, e));

    if !status.success() {
        panic!("{} failed with status: {}", windres, status);
    }

    // Link COFF resource object directly so GNU ld always preserves .rsrc (icon + version + manifest).
    println!("cargo:rustc-link-arg={}", res_obj.display());
}
