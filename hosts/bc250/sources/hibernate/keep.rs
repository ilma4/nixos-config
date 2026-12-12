use std::{
    env, fs,
    io::{self, Read, Write},
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::{self, Command},
};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const ESP: &str = "/boot/bc250-hibernate";
const STATE: &str = "/var/lib/bc250-hibernate";
const ENTRY: &str = "bc250-hibernate-resume.conf";
const ENTRY_PATH: &str = "/boot/loader/entries/bc250-hibernate-resume.conf";
const ONESHOT: &str =
    "/sys/firmware/efi/efivars/LoaderEntryOneShot-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f";
const MODULES: &str = "/usr/lib/modules";
const OWNED: &str = ".bc250-hibernate-restored";

fn output(mut cmd: Command) -> Result<String> {
    let out = cmd.env("LC_ALL", "C").output()?;
    if !out.status.success() {
        return Err(format!(
            "{cmd:?}: {} {}",
            out.status,
            String::from_utf8_lossy(&out.stderr)
        )
        .into());
    }
    Ok(String::from_utf8(out.stdout)?.trim().to_owned())
}
fn query(bin: &str, args: &[&str]) -> Result<String> {
    let mut cmd = Command::new(bin);
    cmd.args(args);
    output(cmd)
}
fn read(path: impl AsRef<Path>) -> Result<String> {
    Ok(fs::read_to_string(path)?.trim().to_owned())
}
fn remove(path: impl AsRef<Path>) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        result => result,
    }
}
fn rmtree(path: impl AsRef<Path>) -> io::Result<()> {
    match fs::remove_dir_all(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        result => result,
    }
}
fn put(path: impl AsRef<Path>, data: &str) -> Result<()> {
    let path = path.as_ref();
    let tmp = path.with_extension("tmp");
    let mut file = fs::File::create(&tmp)?;
    if path == Path::new(&format!("{STATE}/pending")) {
        file.set_permissions(fs::Permissions::from_mode(0o644))?;
    }
    file.write_all(data.as_bytes())?;
    file.sync_all()?;
    fs::rename(tmp, path)?;
    Ok(())
}
fn boot_id() -> Result<String> {
    read("/proc/sys/kernel/random/boot_id")
}
fn flavour(release: &str) -> Result<&'static str> {
    if release.is_empty()
        || !release
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._+-".contains(&c))
    {
        return Err("invalid kernel release".into());
    }
    ["linux-cachyos-bc250", "linux-cachyos-lts"]
        .into_iter()
        .find(|f| release.ends_with(&format!("-{}", &f[6..])))
        .ok_or_else(|| format!("unsupported kernel: {release}").into())
}
fn esp() -> Result<()> {
    if query("/usr/bin/findmnt", &["-nro", "PARTUUID", "-M", "/boot"])?
        != "00dd4a68-ef08-42e0-849e-036c2c708ad1"
    {
        return Err("BC-250 EFI partition is not mounted at /boot".into());
    }
    Ok(())
}
fn sync(path: &str) -> Result<()> {
    query("/usr/bin/sync", &["-f", path]).map(|_| ())
}
fn marker() -> Result<Option<(String, String)>> {
    match fs::read_to_string(format!("{STATE}/saved")) {
        Ok(s) => {
            let (id, release) = s.trim().split_once(' ').ok_or("bad saved marker")?;
            flavour(release)?;
            Ok(Some((id.to_owned(), release.to_owned())))
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}
fn runtime(name: &str) -> bool {
    matches!(name, "kernel" | "updates" | "extramodules" | "vdso") || name.starts_with("modules.")
}
fn copy(source: &Path, dest: &Path, missing_only: bool) -> Result<()> {
    let mut cmd = Command::new("/usr/bin/cp");
    cmd.args(["-a", "--reflink=auto"]);
    if missing_only {
        cmd.arg("--update=none");
    }
    cmd.arg("--").arg(source).arg(dest);
    output(cmd).map(|_| ())
}

fn oneshot() -> Result<Option<String>> {
    match fs::read(ONESHOT) {
        Ok(data) if data.len() >= 4 && data.len() % 2 == 0 => {
            let chars: Vec<_> = data[4..]
                .chunks_exact(2)
                .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
                .take_while(|c| *c != 0)
                .collect();
            Ok(Some(String::from_utf16(&chars)?))
        }
        Ok(_) => Err("malformed EFI LoaderEntryOneShot".into()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}
fn clear_entry() -> Result<()> {
    if oneshot()?.as_deref() == Some(ENTRY) {
        query("/usr/bin/bootctl", &["set-oneshot", ""])?;
    }
    remove(ENTRY_PATH)?;
    Ok(())
}
fn cleanup() -> Result<()> {
    clear_entry()?;
    if let Some((id, release)) = marker()? {
        if id == boot_id()? {
            return Ok(());
        }
        let mods = PathBuf::from(MODULES).join(release);
        if mods.join(OWNED).exists() {
            // A package reinstall may have reclaimed this directory.
            if !mods.join("vmlinuz").exists() && !mods.join("pkgbase").exists() {
                for entry in fs::read_dir(&mods)? {
                    let entry = entry?;
                    if runtime(&entry.file_name().to_string_lossy()) {
                        if entry.file_type()?.is_dir() {
                            rmtree(entry.path())?;
                        } else {
                            remove(entry.path())?;
                        }
                    }
                }
            }
            remove(mods.join(OWNED))?;
            if fs::read_dir(&mods)?.next().is_none() {
                fs::remove_dir(&mods)?;
            }
        }
        println!("Removed preserved kernel after a fresh boot");
    }
    rmtree(ESP)?;
    rmtree(format!("{STATE}/modules"))?;
    remove(format!("{STATE}/pending"))?;
    remove(format!("{STATE}/saved"))?;
    Ok(())
}

// bzImage setup header: kernel_version is a little-endian offset from 0x200.
fn image_release(path: &Path) -> Result<String> {
    let mut data = Vec::new();
    fs::File::open(path)?.take(0x10200).read_to_end(&mut data)?;
    if data.get(0x202..0x206) != Some(b"HdrS") {
        return Err("not an x86 Linux boot image".into());
    }
    let off = u16::from_le_bytes(
        data.get(0x20e..0x210)
            .ok_or("short setup header")?
            .try_into()?,
    ) as usize
        + 0x200;
    let tail = data.get(off..).ok_or("invalid kernel version offset")?;
    let end = tail
        .iter()
        .position(|&b| b == b' ' || b == 0)
        .ok_or("missing kernel version")?;
    Ok(std::str::from_utf8(&tail[..end])?.to_owned())
}
fn installed(flavour: &str) -> (String, String) {
    (
        format!("/boot/vmlinuz-{flavour}"),
        format!("/boot/initramfs-{flavour}.img"),
    )
}
fn validate_pair(kernel: &str, initrd: &str, release: &str) -> Result<()> {
    if image_release(Path::new(kernel))? != release {
        return Err("installed boot image does not match the running kernel; reboot first".into());
    }
    let contents = query("/usr/bin/lsinitcpio", &["-l", initrd])?;
    let prefix = format!("usr/lib/modules/{release}/");
    if !contents.lines().any(|line| line.starts_with(&prefix))
        || !contents.lines().any(|line| {
            line == "usr/lib/systemd/system-generators/systemd-hibernate-resume-generator"
        })
    {
        return Err("initramfs does not match the running kernel or lacks resume support".into());
    }
    Ok(())
}
fn save(id: &str, release: &str, base: &str) -> Result<()> {
    let (kernel, initrd) = installed(base);
    validate_pair(&kernel, &initrd, release)?;
    let modules = PathBuf::from(MODULES).join(release);
    if read(modules.join("pkgbase"))? != base || !modules.join("modules.dep.bin").is_file() {
        return Err("running kernel module tree is incomplete".into());
    }
    fs::create_dir(ESP)?;
    let stash = PathBuf::from(STATE).join("modules");
    fs::create_dir(&stash)?;
    fs::set_permissions(&stash, fs::Permissions::from_mode(0o700))?;
    for path in [(&kernel, "kernel"), (&initrd, "initrd")] {
        // FAT has no Unix ownership or permission metadata to preserve.
        fs::copy(path.0, Path::new(ESP).join(path.1))?;
    }
    for file in fs::read_dir(&modules)? {
        let file = file?;
        if runtime(&file.file_name().to_string_lossy()) {
            copy(&file.path(), &stash, false)?;
        }
    }
    sync(ESP)?;
    sync(STATE)?;
    put(format!("{STATE}/saved"), &format!("{id} {release}\n"))?;
    sync(STATE)?;
    println!("Preserved running kernel {release} for hibernation");
    Ok(())
}
fn same_file(a: &str, b: &str) -> Result<bool> {
    let status = Command::new("/usr/bin/cmp").args(["-s", a, b]).status()?;
    match status.code() {
        Some(0) => Ok(true),
        Some(1) => Ok(false),
        _ => Err(format!("cannot compare {a} and {b}").into()),
    }
}
fn pending(id: &str, release: &str, base: &str) -> Result<()> {
    let (kernel, _) = installed(base);
    if Path::new(&kernel).is_file() && same_file(&kernel, &format!("{ESP}/kernel"))? {
        remove(format!("{STATE}/pending"))?;
    } else {
        put(format!("{STATE}/pending"), &format!("{id} {release}\n"))?;
    }
    Ok(())
}
fn restore_modules(release: &str) -> Result<()> {
    let mods = PathBuf::from(MODULES).join(release);
    if mods.join("vmlinuz").is_file() && mods.join("modules.dep.bin").is_file() {
        return Ok(());
    }
    fs::create_dir_all(&mods)?;
    put(mods.join(OWNED), "restored for the previous boot\n")?;
    for entry in fs::read_dir(format!("{STATE}/modules"))? {
        copy(&entry?.path(), &mods, true)?;
    }
    Ok(())
}
fn swap() -> Result<(String, u64)> {
    if !read("/proc/swaps")?
        .lines()
        .skip(1)
        .any(|l| l.split_whitespace().next() == Some("/swapfile"))
    {
        return Err("/swapfile is not active".into());
    }
    let info = query(
        "/usr/bin/findmnt",
        &["-nro", "FSTYPE,UUID", "-T", "/swapfile"],
    )?;
    let (fstype, uuid) = info
        .split_once(' ')
        .ok_or("missing swapfile filesystem type or UUID")?;
    let uuid = uuid.trim();
    if uuid.is_empty() || !uuid.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-') {
        return Err("invalid swapfile device UUID".into());
    }
    let offset = match fstype {
        "btrfs" => {
            let map = query(
                "/usr/bin/btrfs",
                &["inspect-internal", "map-swapfile", "-r", "/swapfile"],
            )?;
            let offset = map.trim().parse::<u64>()?;
            if offset == 0 {
                return Err("invalid resume offset".into());
            }
            offset
        }
        "ext4" => {
            let pagesize = query("/usr/bin/getconf", &["PAGE_SIZE"])?;
            let map = query(
                "/usr/bin/filefrag",
                &[&format!("-b{pagesize}"), "-v", "/swapfile"],
            )?;
            swap_offset(&map)?
        }
        _ => return Err(format!("unsupported swapfile filesystem: {fstype}").into()),
    };
    Ok((uuid.to_owned(), offset))
}
fn swap_offset(map: &str) -> Result<u64> {
    let mut fields = map
        .lines()
        .find_map(|line| line.trim_start().strip_prefix("0:"))
        .ok_or("no swapfile extent 0")?
        .split_whitespace();
    if fields.next() != Some("0..") || !fields.next().is_some_and(|s| s.ends_with(':')) {
        return Err("extent 0 does not start at offset zero".into());
    }
    let offset = fields
        .next()
        .and_then(|s| s.strip_suffix(".."))
        .ok_or("missing physical offset")?
        .parse::<u64>()?;
    if offset == 0 {
        return Err("invalid physical offset".into());
    }
    Ok(offset)
}
fn resume_options(cmdline: &str, uuid: &str, offset: u64) -> String {
    let mut blacklist: Vec<_> = cmdline
        .split_whitespace()
        .filter_map(|s| s.strip_prefix("module_blacklist="))
        .flat_map(|s| s.split(','))
        .filter(|s| !s.is_empty())
        .collect();
    if !blacklist.contains(&"amdgpu") {
        blacklist.push("amdgpu");
    }
    let options = cmdline
        .split_whitespace()
        .filter(|s| {
            ![
                "initrd=",
                "BOOT_IMAGE=",
                "resume=",
                "resume_offset=",
                "bc250.boot-assessment=",
                "module_blacklist=",
                "nvme.poll_queues=",
            ]
            .iter()
            .any(|key| s.starts_with(key))
                && *s != "noresume"
                && *s != "systemd.mask=systemd-bless-boot.service"
        })
        .collect::<Vec<_>>()
        .join(" ");
    // The restored kernel keeps its original GPU driver and NVMe queues.
    format!(
        "{options} resume=UUID={uuid} resume_offset={offset} module_blacklist={} nvme.poll_queues=0",
        blacklist.join(",")
    )
}
fn prepare_clock() -> Result<()> {
    let cpu = Path::new("/sys/devices/system/cpu");
    if read(cpu.join("online"))? != read(cpu.join("present"))? {
        return Err("some CPUs are offline (possibly after S3); reboot before hibernating".into());
    }
    // The existing BC-250 sleep helper documents HPET reading all ones on
    // image restore. Prevent it from being used by the restored kernel.
    let clock = Path::new("/sys/devices/system/clocksource/clocksource0");
    if read(clock.join("available_clocksource"))?
        .split_whitespace()
        .any(|s| s == "hpet")
    {
        fs::write(clock.join("unbind_clocksource"), b"hpet\n")?;
    }
    Ok(())
}
fn hibernate(id: &str, release: &str, base: &str) -> Result<()> {
    if Path::new("/var/lib/pacman/db.lck").exists() {
        return Err("pacman is in progress; wait before hibernating".into());
    }
    if let Some(next) = oneshot()? {
        if next != ENTRY {
            return Err(format!("another one-shot boot ({next}) is already scheduled").into());
        }
    }
    let (kernel, initrd) = if marker()?.as_ref() == Some(&(id.into(), release.into())) {
        restore_modules(release)?;
        (format!("{ESP}/kernel"), format!("{ESP}/initrd"))
    } else {
        installed(base)
    };
    validate_pair(&kernel, &initrd, release)?;
    let (uuid, offset) = swap()?;
    let options = resume_options(&read("/proc/cmdline")?, &uuid, offset);
    let boot_path = |file: &str| file.strip_prefix("/boot").unwrap().to_owned();
    let body = format!(
        "title BC-250: resume hibernation ({release})\nlinux {}\ninitrd {}\noptions {options}\n",
        boot_path(&kernel),
        boot_path(&initrd)
    );
    let result = (|| {
        put(ENTRY_PATH, &body)?;
        sync("/boot")?;
        query("/usr/bin/bootctl", &["set-oneshot", ENTRY])?;
        if oneshot()?.as_deref() != Some(ENTRY) {
            return Err("could not verify EFI one-shot resume entry".into());
        }
        prepare_clock()?;
        println!("Hibernating with resume kernel {release} at {kernel}");
        let status = Command::new("/usr/lib/systemd/systemd-sleep")
            .arg("hibernate")
            .status()?;
        if !status.success() {
            return Err(format!("systemd-sleep failed: {status}").into());
        }
        Ok(())
    })();
    let cleared = clear_entry();
    result.and(cleared)
}

fn run() -> Result<()> {
    let action = env::args().nth(1).ok_or("missing command")?;
    let id = boot_id()?;
    if action == "bar" {
        if let Ok(pending) = read(format!("{STATE}/pending")) {
            if pending.split_whitespace().next() == Some(id.as_str()) {
                println!("Kernel updated: reboot pending");
            }
        }
        return Ok(());
    }
    let lock = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open("/run/bc250-hibernate.lock")?;
    lock.try_lock()
        .map_err(|e| format!("hibernate/pacman guard is busy: {e}"))?;
    let release = read("/proc/sys/kernel/osrelease")?;
    match action.as_str() {
        "before" => {
            let base = match flavour(&release) {
                Ok(base) => base,
                Err(_) => return Ok(()),
            };
            let mut targets = String::new();
            io::stdin().read_to_string(&mut targets)?;
            if !targets
                .lines()
                .any(|line| line == base || line == "mkinitcpio" || line == "mkinitcpio-git")
            {
                return Ok(());
            }
            esp()?;
            cleanup()?;
            if marker()?.is_none() {
                save(&id, &release, base)?;
            }
            Ok(())
        }
        "after" => {
            if marker()?.as_ref() == Some(&(id.clone(), release.clone())) {
                esp()?;
                let display = pending(&id, &release, flavour(&release)?);
                let restore = restore_modules(&release);
                display.and(restore)?;
            }
            Ok(())
        }
        "cleanup" => {
            esp()?;
            cleanup()
        }
        "hibernate" => {
            esp()?;
            hibernate(&id, &release, flavour(&release)?)
        }
        _ => Err(format!("unknown command: {action}").into()),
    }
}
fn main() {
    if let Err(error) = run() {
        eprintln!("bc250-hibernate: {error}");
        process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn select_supported_release() {
        assert_eq!(
            flavour("7.3.8-1.482-cachyos-bc250").unwrap(),
            "linux-cachyos-bc250"
        );
        assert_eq!(
            flavour("6.18.67-1-cachyos-lts").unwrap(),
            "linux-cachyos-lts"
        );
        assert!(flavour("../cachyos-lts").is_err());
    }
    #[test]
    fn parse_extent_in_pages() {
        assert_eq!(
            swap_offset("header\n   0: 0.. 0: 4773888.. 4773888: 1:").unwrap(),
            4773888
        );
        assert!(swap_offset("0: 1.. 2: 99.. 100:").is_err());
        assert!(swap_offset("0: 0.. 2: unknown").is_err());
    }
    #[test]
    fn no_boot_guard_on_resume() {
        assert_eq!(
            resume_options(
                r"initrd=\a root=UUID=a noresume resume=foo resume_offset=1 nvme.poll_queues=1 bc250.boot-assessment=1 systemd.mask=systemd-bless-boot.service module_blacklist=test",
                "a",
                471
            ),
            "root=UUID=a resume=UUID=a resume_offset=471 module_blacklist=test,amdgpu nvme.poll_queues=0"
        );
    }
}
