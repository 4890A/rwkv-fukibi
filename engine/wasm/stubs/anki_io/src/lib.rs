// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::fs::File;
use std::io;
use std::path::Path;

pub fn new_tempfile_in_parent_of(path: &Path) -> io::Result<File> {
    File::create(path)
}
pub fn atomic_rename(_file: File, _path: &Path, _overwrite: bool) -> io::Result<()> {
    Ok(())
}
pub fn open_file(path: &Path) -> io::Result<File> {
    File::open(path)
}
pub fn remove_file(path: &Path) -> io::Result<()> {
    std::fs::remove_file(path)
}
