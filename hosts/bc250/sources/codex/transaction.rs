//! Record exact libalpm repository selection and start the scoped review broker.
//! Built as a cdylib loaded only by the guarded pacman launcher.
#![deny(unsafe_op_in_unsafe_fn)]

use std::ffi::{c_char, c_int, c_void, CStr};
use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{self, Write};
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, OpenOptionsExt};
use std::path::PathBuf;
use std::process::{Child, Command};
use std::time::{Duration, Instant};

#[repr(C)]
struct AlpmList {
    data: *mut c_void,
    prev: *mut AlpmList,
    next: *mut AlpmList,
}

// libalpm owns every handle/package/list/string passed through this interface.
// These symbols are resolved against the libalpm already loaded by pacman,
// without a dependency on a particular libalpm SONAME.
extern "C" {
    fn alpm_option_get_root(handle: *mut c_void) -> *const c_char;
    fn alpm_option_get_cachedirs(handle: *mut c_void) -> *mut AlpmList;
    fn alpm_trans_get_add(handle: *mut c_void) -> *mut AlpmList;
    fn alpm_pkg_get_db(package: *mut c_void) -> *mut c_void;
    fn alpm_db_get_name(db: *mut c_void) -> *const c_char;
    fn alpm_pkg_get_name(package: *mut c_void) -> *const c_char;
    fn alpm_pkg_get_version(package: *mut c_void) -> *const c_char;
    fn alpm_pkg_get_filename(package: *mut c_void) -> *const c_char;
    fn alpm_pkg_get_sha256sum(package: *mut c_void) -> *const c_char;
    fn geteuid() -> u32;
    fn unsetenv(name: *const c_char) -> c_int;
}

#[link(name = "dl")]
extern "C" {
    fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
}

extern "C" fn clear_preload() {
    // Runs during loader initialization, before pacman starts child processes.
    unsafe {
        unsetenv(c"LD_PRELOAD".as_ptr());
    }
}

#[used]
#[link_section = ".init_array"]
static INITIALIZER: extern "C" fn() = clear_preload;

fn quoted(value: &str) -> String {
    let mut output = String::from("\"");
    for ch in value.chars() {
        match ch {
            '"' => output.push_str("\\\""),
            '\\' => output.push_str("\\\\"),
            ch if (ch as u32) < 32 => output.push_str(&format!("\\u{:04x}", ch as u32)),
            ch => output.push(ch),
        }
    }
    output.push('"');
    output
}

unsafe fn owned_string(pointer: *const c_char) -> io::Result<String> {
    if pointer.is_null() {
        return Ok(String::new());
    }
    // libalpm guarantees NUL-terminated strings valid for this transaction.
    unsafe { CStr::from_ptr(pointer) }
        .to_str()
        .map(str::to_owned)
        .map_err(|_| io::Error::other("invalid UTF-8 in transaction metadata"))
}

unsafe fn manifest(handle: *mut c_void) -> io::Result<(String, bool)> {
    let root = unsafe { owned_string(alpm_option_get_root(handle))? };
    let mut cachedirs = Vec::new();
    let mut packages = Vec::new();
    let mut needs_review = false;
    let mut item = unsafe { alpm_option_get_cachedirs(handle) };
    while !item.is_null() {
        // The list is owned by the live libalpm handle and cannot be changed
        // while this synchronous commit interceptor reads it.
        let value = unsafe { owned_string((*item).data.cast())? };
        cachedirs.push(quoted(&value));
        item = unsafe { (*item).next };
    }
    item = unsafe { alpm_trans_get_add(handle) };
    while !item.is_null() {
        let package = unsafe { (*item).data };
        let db = unsafe { alpm_pkg_get_db(package) };
        let repo = if db.is_null() {
            String::from("<local>")
        } else {
            unsafe { owned_string(alpm_db_get_name(db))? }
        };
        needs_review |= repo == "bc250-cachyos";
        let name = unsafe { owned_string(alpm_pkg_get_name(package))? };
        let version = unsafe { owned_string(alpm_pkg_get_version(package))? };
        let filename = unsafe { owned_string(alpm_pkg_get_filename(package))? };
        let checksum = unsafe { owned_string(alpm_pkg_get_sha256sum(package))? };
        packages.push(format!(
            "{{\"repo\":{},\"name\":{},\"version\":{},\"filename\":{},\"sha256\":{}}}",
            quoted(&repo),
            quoted(&name),
            quoted(&version),
            quoted(&filename),
            quoted(&checksum)
        ));
        item = unsafe { (*item).next };
    }
    Ok((
        format!(
            "{{\"pid\":{},\"root\":{},\"cachedirs\":[{}],\"packages\":[{}]}}\n",
            std::process::id(),
            quoted(&root),
            cachedirs.join(","),
            packages.join(",")
        ),
        needs_review,
    ))
}

struct ReviewGuard {
    manifest: PathBuf,
    socket: PathBuf,
    broker: Option<Child>,
}

impl Drop for ReviewGuard {
    fn drop(&mut self) {
        if let Some(child) = &mut self.broker {
            // Child owns the PID until wait, so cleanup cannot kill a recycled PID.
            if !matches!(child.try_wait(), Ok(Some(_))) {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
        let _ = fs::remove_file(&self.socket);
        let _ = fs::remove_file(&self.manifest);
    }
}

fn prepare(contents: &str, needs_review: bool) -> io::Result<ReviewGuard> {
    let directory = PathBuf::from("/run/bc250-codex");
    match DirBuilder::new().mode(0o700).create(&directory) {
        Ok(()) => (),
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => (),
        Err(error) => return Err(error),
    }
    let metadata = fs::symlink_metadata(&directory)?;
    if !metadata.is_dir() || metadata.uid() != 0 || metadata.mode() & 0o077 != 0 {
        return Err(io::Error::other("insecure transaction directory"));
    }
    let pid = std::process::id();
    let manifest = directory.join(format!("{pid}.json"));
    // create_new is O_EXCL; it rejects existing files and symlinks atomically.
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&manifest)?;
    let mut guard = ReviewGuard {
        manifest,
        socket: directory.join(format!("{pid}.sock")),
        broker: None,
    };
    file.write_all(contents.as_bytes())?;
    drop(file);
    if needs_review {
        // Spawn before libalpm enters its hook network namespace. Rust's process
        // API performs the fork/exec plumbing; no Rust code runs after raw fork.
        guard.broker = Some(
            Command::new("/usr/bin/python3")
                .arg("/usr/local/libexec/bc250-codex/broker.py")
                .arg(pid.to_string())
                .spawn()?,
        );
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            if let Ok(socket) = fs::symlink_metadata(&guard.socket) {
                if socket.file_type().is_socket() && socket.uid() == 0 && socket.mode() & 0o077 == 0
                {
                    break;
                }
            }
            if let Some(child) = &mut guard.broker {
                if child.try_wait()?.is_some() {
                    return Err(io::Error::other(
                        "review helper exited before becoming ready",
                    ));
                }
            }
            if Instant::now() >= deadline {
                return Err(io::Error::other("review helper failed to start"));
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    Ok(guard)
}

type Commit = unsafe extern "C" fn(*mut c_void, *mut *mut c_void) -> c_int;

unsafe fn commit_with_review(handle: *mut c_void, data: *mut *mut c_void) -> io::Result<c_int> {
    // POSIX RTLD_NEXT resolves the implementation after this interposing library.
    let symbol = unsafe { dlsym((-1_isize) as *mut c_void, c"alpm_trans_commit".as_ptr()) };
    if symbol.is_null() {
        return Err(io::Error::other("cannot resolve libalpm commit"));
    }
    let commit: Commit = unsafe { std::mem::transmute(symbol) };
    if unsafe { geteuid() } != 0 || std::env::var("NO_PACKAGE_REVIEW").as_deref() == Ok("true") {
        return Ok(unsafe { commit(handle, data) });
    }
    let (contents, needs_review) = unsafe { manifest(handle)? };
    let _guard = prepare(&contents, needs_review)?;
    Ok(unsafe { commit(handle, data) })
}

/// libalpm interposition ABI. Errors and panics stop the commit.
///
/// # Safety
/// Called by pacman with a live libalpm handle and its transaction error pointer.
#[no_mangle]
pub unsafe extern "C" fn alpm_trans_commit(handle: *mut c_void, data: *mut *mut c_void) -> c_int {
    match std::panic::catch_unwind(|| unsafe { commit_with_review(handle, data) }) {
        Ok(Ok(status)) => status,
        Ok(Err(error)) => {
            eprintln!("bc250-codex: {error}");
            -1
        }
        Err(_) => {
            eprintln!("bc250-codex: recorder panicked; commit blocked");
            -1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_escaping_preserves_unicode_and_escapes_controls() {
        assert_eq!(
            quoted("a\"\\\n\t\0é"),
            "\"a\\\"\\\\\\u000a\\u0009\\u0000é\""
        );
    }

    #[test]
    fn optional_null_strings_are_empty() {
        assert_eq!(unsafe { owned_string(std::ptr::null()) }.unwrap(), "");
    }

    #[test]
    fn invalid_utf8_is_rejected() {
        let invalid = [0xff_u8, 0];
        assert!(unsafe { owned_string(invalid.as_ptr().cast()) }.is_err());
    }
}
