// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! In place of rayon for the WebAssembly engine, which has one thread: the
//! parts of rayon's interface the fork's recall code and fsrs use, each
//! doing its work in turn on the calling thread.

pub fn current_num_threads() -> usize {
    1
}

pub fn join<A, B, RA, RB>(a: A, b: B) -> (RA, RB)
where
    A: FnOnce() -> RA,
    B: FnOnce() -> RB,
{
    (a(), b())
}

pub struct Scope;
impl Scope {
    pub fn spawn<'s>(&self, f: impl FnOnce(&Scope) + 's) {
        f(self);
    }
}

pub fn scope<'s, R>(f: impl FnOnce(&Scope) -> R + 's) -> R {
    f(&Scope)
}

pub struct ThreadPool;
impl ThreadPool {
    pub fn install<R>(&self, f: impl FnOnce() -> R) -> R {
        f()
    }
}

pub struct ThreadPoolBuilder;
impl ThreadPoolBuilder {
    pub fn new() -> Self {
        Self
    }
    pub fn num_threads(self, _: usize) -> Self {
        self
    }
    pub fn build(self) -> Result<ThreadPool, std::io::Error> {
        Ok(ThreadPool)
    }
}

pub mod iter {
    pub trait IntoParallelIterator: IntoIterator + Sized {
        fn into_par_iter(self) -> Self::IntoIter {
            self.into_iter()
        }
    }
    impl<I: IntoIterator> IntoParallelIterator for I {}

    pub trait IntoParallelRefIterator<'a> {
        type Iter: Iterator;
        fn par_iter(&'a self) -> Self::Iter;
    }

    impl<'a, T: 'a> IntoParallelRefIterator<'a> for [T] {
        type Iter = std::slice::Iter<'a, T>;
        fn par_iter(&'a self) -> Self::Iter {
            self.iter()
        }
    }

    impl<'a, T: 'a> IntoParallelRefIterator<'a> for Vec<T> {
        type Iter = std::slice::Iter<'a, T>;
        fn par_iter(&'a self) -> Self::Iter {
            self.iter()
        }
    }

    pub trait ParallelIterator: Iterator + Sized {
        fn map_init<I, T, R, F>(self, mut init: I, mut op: F) -> std::vec::IntoIter<R>
        where
            I: FnMut() -> T,
            F: FnMut(&mut T, Self::Item) -> R,
        {
            let mut state = init();
            let v: Vec<R> = self.map(|item| op(&mut state, item)).collect();
            v.into_iter()
        }

        fn reduce<ID, OP>(self, identity: ID, op: OP) -> Self::Item
        where
            ID: Fn() -> Self::Item,
            OP: Fn(Self::Item, Self::Item) -> Self::Item,
        {
            self.fold(identity(), op)
        }

        fn try_for_each_init<I, T, E, OP>(mut self, mut init: I, mut op: OP) -> Result<(), E>
        where
            I: FnMut() -> T,
            OP: FnMut(&mut T, Self::Item) -> Result<(), E>,
        {
            let mut state = init();
            for item in &mut self {
                op(&mut state, item)?;
            }
            Ok(())
        }
    }
    impl<I: Iterator> ParallelIterator for I {}

    pub trait IndexedParallelIterator: ParallelIterator {}
    impl<I: Iterator> IndexedParallelIterator for I {}
}

pub mod prelude {
    pub use crate::iter::{
        IndexedParallelIterator, IntoParallelIterator, IntoParallelRefIterator, ParallelIterator,
    };

    pub trait ParallelSlice<T> {
        fn par_chunks(&self, chunk_size: usize) -> std::slice::Chunks<'_, T>;
        fn par_chunks_exact(&self, chunk_size: usize) -> std::slice::ChunksExact<'_, T>;
    }

    impl<T> ParallelSlice<T> for [T] {
        fn par_chunks(&self, chunk_size: usize) -> std::slice::Chunks<'_, T> {
            self.chunks(chunk_size)
        }
        fn par_chunks_exact(&self, chunk_size: usize) -> std::slice::ChunksExact<'_, T> {
            self.chunks_exact(chunk_size)
        }
    }

    pub trait ParallelSliceMut<T> {
        fn par_iter_mut(&mut self) -> std::slice::IterMut<'_, T>;
        fn par_chunks_mut(&mut self, chunk_size: usize) -> std::slice::ChunksMut<'_, T>;
    }

    impl<T> ParallelSliceMut<T> for [T] {
        fn par_iter_mut(&mut self) -> std::slice::IterMut<'_, T> {
            self.iter_mut()
        }
        fn par_chunks_mut(&mut self, chunk_size: usize) -> std::slice::ChunksMut<'_, T> {
            self.chunks_mut(chunk_size)
        }
    }
}
