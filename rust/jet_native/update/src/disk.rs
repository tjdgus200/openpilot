use crate::{
    manifest::{Asset, JSON_LIMIT},
    Error, Result,
};
use serde::{de::DeserializeOwned, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    path::{Component, Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    time::{SystemTime, UNIX_EPOCH},
};

pub(crate) fn exists(path: &Path) -> Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error.into()),
    }
}
pub(crate) fn owned(path: &Path, directory: bool) -> Result<()> {
    let meta = fs::symlink_metadata(path)?;
    if if directory {
        !meta.is_dir()
    } else {
        !meta.is_file()
    } {
        return Err(Error::Invalid("Invalid release file/directory"));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if meta.uid() != 0 || meta.mode() & 0o022 != 0 {
            return Err(Error::Invalid("Local owner permission required"));
        }
    }
    Ok(())
}
pub(crate) fn chmod(path: &Path, mode: u32) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(mode))?;
    }
    #[cfg(not(unix))]
    let _ = (path, mode);
    Ok(())
}
pub(crate) fn mkdir_owned(path: &Path, mode: u32) -> Result<()> {
    if !exists(path)? {
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(mode);
        }
        #[cfg(not(unix))]
        let _ = mode;
        builder.create(path)?;
    }
    owned(path, true)
}
pub(crate) fn remove_file(path: &Path) -> Result<()> {
    match fs::remove_file(path) {
        Ok(_) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error.into()),
    }
}
pub(crate) fn sync_dir(path: &Path) -> Result<()> {
    #[cfg(unix)]
    File::open(path)?.sync_all()?;
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}
pub(crate) fn sync_filesystem() {
    #[cfg(unix)]
    unsafe {
        libc::sync()
    }
}
pub(crate) fn parent(path: &Path) -> Result<&Path> {
    path.parent().ok_or(Error::Invalid("Missing output parent"))
}
pub(crate) fn unix_time() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
pub(crate) fn monotonic() -> f64 {
    #[cfg(unix)]
    {
        let mut time = libc::timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut time) } == 0 {
            return time.tv_sec as f64 + time.tv_nsec as f64 * 1e-9;
        }
    }
    use std::time::Instant;
    static START: std::sync::OnceLock<Instant> = std::sync::OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_secs_f64()
}
fn temporary_name(parent: &Path, prefix: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    parent.join(format!(
        "{prefix}-{}-{:016x}-{}",
        std::process::id(),
        unix_time().to_bits(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ))
}
pub(crate) struct TempDir(pub PathBuf);
impl TempDir {
    pub fn new(parent: &Path, prefix: &str) -> Result<Self> {
        let path = temporary_name(parent, prefix);
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&path)?;
        Ok(Self(path))
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
pub(crate) fn atomic_bytes(path: &Path, data: &[u8], mode: u32) -> Result<()> {
    atomic_write(path, mode, |file| {
        file.write_all(data)?;
        Ok(())
    })
}
pub(crate) fn atomic_json<T: Serialize>(path: &Path, value: &T, mode: u32) -> Result<()> {
    atomic_write(path, mode, |file| {
        serde_json::to_writer(file, value)?;
        Ok(())
    })
}
pub(crate) fn atomic_write(
    path: &Path,
    mode: u32,
    write: impl FnOnce(&mut File) -> Result<()>,
) -> Result<()> {
    let directory = parent(path)?;
    let temporary = temporary_name(directory, ".write");
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(&temporary)?;
    let result = (|| {
        write(&mut file)?;
        chmod(&temporary, mode)?;
        file.sync_all()?;
        drop(file);
        fs::rename(&temporary, path)?;
        sync_dir(directory)
    })();
    if result.is_err() {
        let _ = remove_file(&temporary);
    }
    result
}
pub(crate) fn read_bytes(path: &Path, limit: usize) -> Result<Vec<u8>> {
    let mut data = Vec::new();
    File::open(path)?
        .take(limit as u64 + 1)
        .read_to_end(&mut data)?;
    if data.len() > limit {
        return Err(Error::Invalid("Oversized release metadata"));
    }
    Ok(data)
}
pub(crate) fn read_json<T: DeserializeOwned>(path: &Path) -> Result<T> {
    Ok(serde_json::from_slice(&read_bytes(path, JSON_LIMIT)?)?)
}
pub(crate) fn read_text(path: &Path, limit: usize) -> Result<String> {
    String::from_utf8(read_bytes(path, limit)?)
        .map_err(|_| Error::Invalid("Invalid release metadata encoding"))
}
pub(crate) fn verify_asset(path: &Path, identity: &Asset) -> Result<()> {
    let meta = fs::symlink_metadata(path)?;
    if !meta.is_file() || meta.len() != identity.size {
        return Err(Error::Invalid("Asset checksum/length mismatch"));
    }
    let mut file = File::open(path)?;
    let mut hash = Sha256::new();
    let len = io::copy(&mut file, &mut hash)?;
    if len != identity.size || format!("{:x}", hash.finalize()) != identity.sha256 {
        return Err(Error::Invalid("Asset checksum/length mismatch"));
    }
    Ok(())
}
pub(crate) fn available(path: &Path) -> Result<u64> {
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        let name = std::ffi::CString::new(path.as_os_str().as_bytes())
            .map_err(|_| Error::Invalid("Invalid storage path"))?;
        let mut stat = std::mem::MaybeUninit::<libc::statvfs>::uninit();
        if unsafe { libc::statvfs(name.as_ptr(), stat.as_mut_ptr()) } != 0 {
            return Err(io::Error::last_os_error().into());
        }
        let stat = unsafe { stat.assume_init() };
        return Ok(stat.f_bavail.saturating_mul(stat.f_frsize));
    }
    #[cfg(not(unix))]
    {
        let _ = path;
        Ok(u64::MAX) // The Windows PC harness never runs production storage operations.
    }
}
pub(crate) fn lock(path: &Path) -> Result<File> {
    let mut opts = OpenOptions::new();
    opts.write(true).create(true).truncate(false);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    }
    let file = opts.open(path)?;
    #[cfg(unix)]
    {
        use std::os::fd::AsRawFd;
        if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
            return Err(io::Error::last_os_error().into());
        }
    }
    Ok(file)
}
pub(crate) fn model_owner(path: &Path) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::fd::AsRawFd;
        use std::os::unix::fs::OpenOptionsExt;
        let user = unsafe { libc::getpwnam(c"jetlink".as_ptr()) };
        if user.is_null() {
            return Err(Error::Invalid("Missing jetlink service account"));
        }
        let (uid, gid) = unsafe { ((*user).pw_uid, (*user).pw_gid) };
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(path)?;
        if unsafe { libc::fchown(file.as_raw_fd(), uid, gid) } != 0 {
            return Err(io::Error::last_os_error().into());
        }
        file.sync_all()?;
    }
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}
pub(crate) fn symlink(target: &Path, link: &Path, directory: bool) -> Result<()> {
    #[cfg(unix)]
    {
        let _ = directory;
        std::os::unix::fs::symlink(target, link)?;
    }
    #[cfg(windows)]
    if directory {
        std::os::windows::fs::symlink_dir(target, link)?;
    } else {
        std::os::windows::fs::symlink_file(target, link)?;
    }
    Ok(())
}
pub(crate) fn replace_current(root: &Path, target: &Path, scratch: &str) -> Result<()> {
    let link = root.join(scratch);
    if exists(&link)? {
        fs::remove_file(&link)?;
    }
    symlink(target, &link, true)?;
    fs::rename(link, root.join("current"))?;
    sync_dir(root)
}

fn clean_path(path: &Path, base: &Path, allow_parent: bool) -> Result<PathBuf> {
    let mut normalized = base.to_path_buf();
    for component in path.components() {
        match component {
            Component::Normal(part) if !part.to_string_lossy().contains(['\\', ':']) => {
                normalized.push(part)
            }
            Component::CurDir => {}
            Component::ParentDir if allow_parent && normalized.pop() => {}
            _ => return Err(Error::Invalid("Unsafe host bundle path/link")),
        }
    }
    Ok(normalized)
}
pub(crate) fn extract_bundle(bundle: &Path, target: &Path) -> Result<()> {
    let gzip = flate2::read::GzDecoder::new(File::open(bundle)?);
    let mut archive = tar::Archive::new(gzip);
    let mut links = Vec::new();
    let mut directories = Vec::new();
    let mut total = 0u64;
    for (count, entry) in archive.entries()?.enumerate() {
        let mut entry = entry?;
        let relative = clean_path(&entry.path()?, Path::new(""), false)?;
        if count >= 100_000 {
            return Err(Error::Invalid("Oversized host bundle"));
        }
        let destination = target.join(&relative);
        let mode = entry.header().mode()? & 0o755;
        let kind = entry.header().entry_type();
        if kind.is_dir() {
            fs::create_dir_all(&destination)?;
            directories.push((destination, mode));
        } else if kind.is_file() {
            total = total
                .checked_add(entry.size())
                .ok_or(Error::Invalid("Oversized host bundle"))?;
            if total > 4 << 30 || relative.as_os_str().is_empty() {
                return Err(Error::Invalid("Oversized or invalid host bundle member"));
            }
            fs::create_dir_all(parent(&destination)?)?;
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&destination)?;
            if io::copy(&mut entry, &mut file)? != entry.size() {
                return Err(Error::Invalid("Truncated host bundle member"));
            }
            chmod(&destination, mode)?;
            file.sync_all()?;
        } else if kind.is_symlink() && !relative.as_os_str().is_empty() {
            let path = entry
                .link_name()?
                .ok_or(Error::Invalid("Invalid host bundle link"))?
                .into_owned();
            let resolved = clean_path(&path, parent(&relative)?, true)?;
            if path.as_os_str().is_empty() {
                return Err(Error::Invalid("Empty host bundle link"));
            }
            links.push((destination, path, target.join(resolved)));
        } else {
            return Err(Error::Invalid("Unsafe host bundle member"));
        }
    }
    // Resolve every link chain against archive names before creating any symlinks. A dangling
    // in-tree link is valid in the shipped archives, while a loop or traversal fails validation.
    let index: std::collections::BTreeMap<&Path, &Path> = links
        .iter()
        .map(|(destination, path, _)| (destination.strip_prefix(target).unwrap(), path.as_path()))
        .collect();
    for candidate in index.keys() {
        let mut queue: std::collections::VecDeque<_> = candidate.components().collect();
        let mut current = PathBuf::new();
        let mut followed = 0;
        while let Some(component) = queue.pop_front() {
            match component {
                Component::CurDir => {}
                Component::ParentDir if current.pop() => {}
                Component::Normal(part) => {
                    current.push(part);
                    if let Some(link) = index.get(current.as_path()) {
                        followed += 1;
                        if followed > 40 {
                            return Err(Error::Invalid("Host bundle symlink loop"));
                        }
                        current.pop();
                        for component in link.components().rev() {
                            queue.push_front(component);
                        }
                    }
                }
                _ => {
                    return Err(Error::Invalid(
                        "Host bundle link escapes its release directory",
                    ))
                }
            }
        }
    }
    // Separate symlink creation from regular writes so no extracted file is written through a link.
    for (destination, path, resolved) in links {
        fs::create_dir_all(parent(&destination)?)?;
        symlink(&path, &destination, resolved.is_dir())?;
    }
    for (path, mode) in directories.into_iter().rev() {
        chmod(&path, mode)?;
    }
    Ok(())
}
