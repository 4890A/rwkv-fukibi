// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::Path;

pub const MAIN_DB: &str = "main";

#[derive(Debug)]
pub struct Error(pub String);

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Error {}

pub type Result<T> = std::result::Result<T, Error>;

#[derive(Clone, Copy, Debug)]
pub struct OpenFlags(u32);
impl OpenFlags {
    pub const SQLITE_OPEN_READ_ONLY: Self = Self(1);
    pub const SQLITE_OPEN_READ_WRITE: Self = Self(2);
    pub const SQLITE_OPEN_CREATE: Self = Self(4);
    pub const SQLITE_OPEN_NO_MUTEX: Self = Self(8);
    pub const SQLITE_OPEN_URI: Self = Self(16);
}
impl std::ops::BitOr for OpenFlags {
    type Output = Self;
    fn bitor(self, rhs: Self) -> Self {
        Self(self.0 | rhs.0)
    }
}

pub struct Connection;
pub struct Transaction<'a>(std::marker::PhantomData<&'a ()>);
pub struct Statement<'a>(std::marker::PhantomData<&'a ()>);
pub struct Row<'a>(std::marker::PhantomData<&'a ()>);
pub struct Rows<'a>(std::marker::PhantomData<&'a ()>);

impl<'a> Rows<'a> {
    pub fn next(&mut self) -> Result<Option<&Row<'a>>> {
        Ok(None)
    }
}

pub mod blob {
    use super::*;
    pub struct Blob<'a>(std::marker::PhantomData<&'a ()>);
    impl<'a> Blob<'a> {
        pub fn len(&self) -> usize {
            0
        }
        pub fn is_empty(&self) -> bool {
            true
        }
        pub fn reopen(&mut self, _rowid: i64) -> Result<()> {
            Err(Error("sqlite unavailable".into()))
        }
        pub fn read_at(&self, _buf: &mut [u8], _offset: usize) -> Result<usize> {
            Err(Error("sqlite unavailable".into()))
        }
        pub fn write_at(&mut self, _buf: &[u8], _offset: usize) -> Result<usize> {
            Err(Error("sqlite unavailable".into()))
        }
        pub fn close(self) -> Result<()> {
            Ok(())
        }
    }
    impl<'a> Read for Blob<'a> {
        fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::other("sqlite unavailable"))
        }
    }
    impl<'a> Write for Blob<'a> {
        fn write(&mut self, _: &[u8]) -> io::Result<usize> {
            Err(io::Error::other("sqlite unavailable"))
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }
    impl<'a> Seek for Blob<'a> {
        fn seek(&mut self, _: SeekFrom) -> io::Result<u64> {
            Err(io::Error::other("sqlite unavailable"))
        }
    }
}

pub trait OptionalExtension<T> {
    fn optional(self) -> Result<Option<T>>;
}
impl<T> OptionalExtension<T> for Result<T> {
    fn optional(self) -> Result<Option<T>> {
        Ok(None)
    }
}

pub trait Params {}
impl Params for [(); 0] {}
impl Params for [i64; 1] {}
impl Params for [&str; 1] {}
impl Params for [usize; 1] {}
impl Params for &[()] {}
impl Params for () {}

#[macro_export]
macro_rules! params {
    ($($t:tt)*) => {
        ()
    };
}

impl Connection {
    pub fn open<P: AsRef<Path>>(_: P) -> Result<Self> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn open_with_flags<P: AsRef<Path>>(_: P, _: OpenFlags) -> Result<Self> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn execute_batch(&self, _: &str) -> Result<()> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn execute<P: Params>(&self, _: &str, _: P) -> Result<usize> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn pragma_update<V>(&self, _: Option<&str>, _: &str, _: V) -> Result<()> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn pragma_query_value<T: Default, F>(
        &self,
        _: Option<&str>,
        _: &str,
        _: F,
    ) -> Result<T>
    where
        F: FnOnce(&Row<'_>) -> Result<T>,
    {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn query_row<T, P: Params, F>(&self, _: &str, _: P, _: F) -> Result<T>
    where
        F: FnOnce(&Row<'_>) -> Result<T>,
    {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn prepare(&self, _: &str) -> Result<Statement<'_>> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn transaction(&mut self) -> Result<Transaction<'_>> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn unchecked_transaction(&self) -> Result<Transaction<'_>> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn blob_open(&self, _: &str, _: &str, _: &str, _: i64, _: bool) -> Result<blob::Blob<'_>> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn last_insert_rowid(&self) -> i64 {
        0
    }
    pub fn release_memory(&self) -> Result<()> {
        Ok(())
    }
    pub fn close(self) -> std::result::Result<(), (Self, Error)> {
        Ok(())
    }
}

impl<'a> Transaction<'a> {
    pub fn execute<P: Params>(&self, _: &str, _: P) -> Result<usize> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn query_row<T, P: Params, F>(&self, _: &str, _: P, _: F) -> Result<T>
    where
        F: FnOnce(&Row<'_>) -> Result<T>,
    {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn prepare(&self, _: &str) -> Result<Statement<'_>> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn blob_open(&self, _: &str, _: &str, _: &str, _: i64, _: bool) -> Result<blob::Blob<'_>> {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn last_insert_rowid(&self) -> i64 {
        0
    }
    pub fn commit(self) -> Result<()> {
        Ok(())
    }
}

impl<'a> Statement<'a> {
    pub fn query<P: Params>(&mut self, _: P) -> Result<Rows<'_>> {
        Ok(Rows(std::marker::PhantomData))
    }
    pub fn query_map<T, P, F>(&mut self, _: P, _: F) -> Result<std::vec::IntoIter<Result<T>>>
    where
        F: FnMut(&Row<'_>) -> Result<T>,
    {
        Ok(Vec::new().into_iter())
    }
    pub fn query_row<T, P, F>(&mut self, _: P, _: F) -> Result<T>
    where
        F: FnOnce(&Row<'_>) -> Result<T>,
    {
        Err(Error("sqlite unavailable".into()))
    }
    pub fn execute<P: Params>(&mut self, _: P) -> Result<usize> {
        Err(Error("sqlite unavailable".into()))
    }
}

impl<'a> Row<'a> {
    pub fn get<I, T: Default>(&self, _: I) -> Result<T> {
        Ok(T::default())
    }
    pub fn get_ref<I>(&self, _: I) -> Result<&'a [u8]> {
        Ok(&[])
    }
}

static DUMMY_CONN: Connection = Connection;
impl std::ops::Deref for Transaction<'_> {
    type Target = Connection;
    fn deref(&self) -> &Connection {
        &DUMMY_CONN
    }
}
