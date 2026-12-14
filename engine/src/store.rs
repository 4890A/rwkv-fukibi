// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The state on disk.
//!
//! `save` and `load` write and read the whole state as one file (the first
//! protocol's format). `checkpoint` and `restore` use the fork's own store
//! (`RwkvRuntime::write_warm_up_state_checkpoint`, an SQLite file of
//! parent-linked segments): after the first, a checkpoint holds only the
//! states that changed. What the engine keeps beside the model's state (the
//! cards it knows, the answer times) is in tables of its own in that file.

use std::fs::File;
use std::io::BufReader;
use std::io::BufWriter;
use std::io::Read;
use std::io::Write;
use std::path::Path;
use std::path::PathBuf;

use anki::rwkv::RwkvWarmUpSnapshot;
use anyhow::bail;
use anyhow::Context;
use anyhow::Result;
use rusqlite::params;
use rusqlite::Connection;
use rusqlite::OpenFlags;
use rusqlite::OptionalExtension;
use serde::Deserialize;
use serde::Serialize;
use serde_json::json;

use crate::run::CardInfo;
use crate::run::Sim;

const STATE_MAGIC: &[u8; 8] = b"RWKVSIM1";
/// After the first protocol's content in a `save` file: the last review's id
/// and the answer times.
const MORE_MAGIC: &[u8; 8] = b"RWKVSIM2";
/// The engine's own tables in a checkpoint file.
const BOOK_FORMAT: i64 = 1;
/// Answer times are stored this many to a row.
const TIMES_CHUNK: usize = 65_536;
const TIME_BYTES: usize = 13;
/// A full checkpoint is written after this many that hold changes only, so
/// that reading the state back stays one large read and a few small ones.
const MAX_CHAIN: i64 = 64;

/// What a state file holds beside the model's own state.
#[derive(Serialize, Deserialize)]
struct SavedSim {
    model_key: String,
    day0: i64,
    reviews: u64,
    cards: Vec<(i64, CardInfo)>,
}

/// The checkpoint file the state held was last written to or read from.
pub(crate) struct Store {
    path: PathBuf,
    /// The segment that holds the state as it was then.
    segment: i64,
    /// How many segments that one is read through.
    chain: i64,
    /// How many of the answer times are in the file.
    pub times_saved: usize,
}

fn write_bytes(out: &mut impl Write, bytes: &[u8]) -> std::io::Result<()> {
    out.write_all(&(bytes.len() as u64).to_le_bytes())?;
    out.write_all(bytes)
}

fn read_u64(input: &mut impl Read, remaining: &mut u64) -> Result<u64> {
    if *remaining < 8 {
        bail!("state file ended early");
    }
    let mut bytes = [0; 8];
    input.read_exact(&mut bytes)?;
    *remaining -= 8;
    Ok(u64::from_le_bytes(bytes))
}

fn read_bytes(input: &mut impl Read, remaining: &mut u64) -> Result<Vec<u8>> {
    let len = read_u64(input, remaining)?;
    if len > *remaining {
        bail!("state file truncated (claimed {len} bytes, {} left)", *remaining);
    }
    let size = usize::try_from(len).context("state chunk larger than address space")?;
    let mut bytes = vec![0; size];
    input.read_exact(&mut bytes)?;
    *remaining -= len;
    Ok(bytes)
}

fn read_flag(input: &mut impl Read, remaining: &mut u64, what: &str) -> Result<bool> {
    if *remaining < 1 {
        bail!("state file ended early ({what})");
    }
    let mut flag = [0; 1];
    input.read_exact(&mut flag)?;
    *remaining -= 1;
    match flag[0] {
        0 => Ok(false),
        1 => Ok(true),
        other => bail!("invalid {what} flag {other} in state file"),
    }
}

fn pack_times(times: &[(i64, u8, i32)]) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(times.len() * TIME_BYTES);
    for &(card, rating, duration) in times {
        bytes.extend_from_slice(&card.to_le_bytes());
        bytes.push(rating);
        bytes.extend_from_slice(&duration.to_le_bytes());
    }
    bytes
}

fn unpack_times(bytes: &[u8], into: &mut Vec<(i64, u8, i32)>) -> Result<()> {
    if bytes.len() % TIME_BYTES != 0 {
        bail!("corrupt answer-times chunk ({} bytes)", bytes.len());
    }
    into.reserve(bytes.len() / TIME_BYTES);
    for row in bytes.chunks_exact(TIME_BYTES) {
        into.push((
            i64::from_le_bytes(row[..8].try_into().expect("8 bytes")),
            row[8],
            i32::from_le_bytes(row[9..].try_into().expect("4 bytes")),
        ));
    }
    Ok(())
}

fn meta(connection: &Connection, key: &str) -> Result<Option<i64>> {
    Ok(connection
        .query_row("select value from engine_meta where key = ?", [key], |row| {
            row.get(0)
        })
        .optional()?)
}

/// The generation a checkpoint file was made for, if it is one.
fn generation_of(path: &Path) -> Option<String> {
    let connection = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    connection
        .query_row(
            "select value from store_metadata where key = 'generation'",
            [],
            |row| row.get(0),
        )
        .ok()
}

fn remove_store(path: &Path) -> Result<()> {
    std::fs::remove_file(path).with_context(|| format!("replacing {}", path.display()))?;
    let mut journal = path.as_os_str().to_owned();
    journal.push("-journal");
    let _ = std::fs::remove_file(PathBuf::from(journal));
    Ok(())
}

impl Sim {
    /// What a checkpoint file must have been written for to be read here:
    /// model, precision, and the start of day the days are counted from.
    fn generation(&self) -> String {
        format!("rwkv-sim-2/{}/day0={}", self.model_key, self.book.day0)
    }

    pub(crate) fn save(&mut self, path: &Path) -> Result<serde_json::Value> {
        self.flush()?;
        // The program writes the fork's copy of all states. The WebAssembly
        // engine, whose memory is never given back, has the states written
        // one at a time (engine/wasm/stubs/anki/build.rs): the same bytes.
        #[cfg(not(target_arch = "wasm32"))]
        let snapshot = self.runtime.warm_up_snapshot()?;
        let mut cards: Vec<(i64, CardInfo)> = self
            .book
            .cards
            .iter()
            .map(|(id, card)| (*id, *card))
            .collect();
        cards.sort_unstable_by_key(|(id, _)| *id);
        let header = serde_json::to_vec(&SavedSim {
            model_key: self.model_key.clone(),
            day0: self.book.day0,
            reviews: self.reviews,
            cards,
        })?;
        let mut tmp_name = path.as_os_str().to_owned();
        #[cfg(not(target_arch = "wasm32"))]
        let pid = std::process::id();
        #[cfg(target_arch = "wasm32")]
        let pid = 1u32;
        tmp_name.push(format!(".{pid}.partial"));
        let tmp_path = PathBuf::from(tmp_name);
        let write_result = (|| -> Result<()> {
            let mut out = BufWriter::with_capacity(1 << 20, File::create(&tmp_path)?);
            out.write_all(STATE_MAGIC)?;
            write_bytes(&mut out, &header)?;
            #[cfg(target_arch = "wasm32")]
            self.runtime.write_warm_up_states(&mut out)?;
            #[cfg(not(target_arch = "wasm32"))]
            for states in [
                &snapshot.card_states,
                &snapshot.note_states,
                &snapshot.deck_states,
                &snapshot.preset_states,
            ] {
                out.write_all(&(states.len() as u64).to_le_bytes())?;
                for (id, state) in states {
                    out.write_all(&id.to_le_bytes())?;
                    write_bytes(&mut out, state)?;
                }
            }
            #[cfg(not(target_arch = "wasm32"))]
            match &snapshot.global_state {
                Some(state) => {
                    out.write_all(&[1])?;
                    write_bytes(&mut out, state)?;
                }
                None => out.write_all(&[0])?,
            }
            write_bytes(&mut out, &self.runtime.cache_state())?;
            // An engine of the first protocol stops reading here.
            out.write_all(MORE_MAGIC)?;
            out.write_all(&self.last_review.to_le_bytes())?;
            match self.times.as_ref() {
                Some(times) if self.times_complete => {
                    out.write_all(&[1])?;
                    write_bytes(&mut out, &pack_times(times))?;
                }
                _ => out.write_all(&[0])?,
            }
            out.flush()?;
            Ok(())
        })();
        if let Err(err) = write_result {
            let _ = std::fs::remove_file(&tmp_path);
            return Err(err);
        }
        if let Err(err) = std::fs::rename(&tmp_path, path) {
            let _ = std::fs::remove_file(&tmp_path);
            return Err(err.into());
        }
        Ok(json!({
            "op": "save",
            "reviews": self.reviews,
            "cards": self.book.cards.len(),
            "bytes": std::fs::metadata(path)?.len(),
        }))
    }

    pub(crate) fn load(&mut self, path: &Path) -> Result<serde_json::Value> {
        let file = File::open(path)?;
        let mut remaining = file.metadata()?.len();
        let mut input = BufReader::with_capacity(1 << 20, file);
        if remaining < 8 {
            bail!("not a rwkv-sim state file");
        }
        let mut magic = [0; 8];
        input.read_exact(&mut magic)?;
        remaining -= 8;
        if &magic != STATE_MAGIC {
            bail!("not a rwkv-sim state file");
        }
        let saved: SavedSim = serde_json::from_slice(&read_bytes(&mut input, &mut remaining)?)?;
        if saved.model_key != self.model_key {
            bail!(
                "the state was saved with {}, this run uses {}",
                saved.model_key,
                self.model_key
            );
        }
        let read_states =
            |input: &mut BufReader<File>, remaining: &mut u64| -> Result<Vec<(i64, Vec<u8>)>> {
                let count = read_u64(input, remaining)?;
                // Each entry has at least 8 bytes of id + 8 bytes of length.
                if count > *remaining / 16 {
                    bail!("state file truncated (claimed {count} entries, {} bytes left)", *remaining);
                }
                let cap = usize::try_from(count).context("state count larger than address space")?;
                let mut states = Vec::with_capacity(cap);
                for _ in 0..count {
                    let id = read_u64(input, remaining)? as i64;
                    states.push((id, read_bytes(input, remaining)?));
                }
                Ok(states)
            };
        let card_states = read_states(&mut input, &mut remaining)?;
        let note_states = read_states(&mut input, &mut remaining)?;
        let deck_states = read_states(&mut input, &mut remaining)?;
        let preset_states = read_states(&mut input, &mut remaining)?;
        let global_state = if read_flag(&mut input, &mut remaining, "global_state")? {
            Some(read_bytes(&mut input, &mut remaining)?)
        } else {
            None
        };
        let cache = read_bytes(&mut input, &mut remaining)?;
        let mut times = Vec::new();
        let mut last_review = 0;
        let mut has_times = false;
        if remaining > 0 {
            if remaining < 8 {
                bail!("corrupt trailing bytes in state file");
            }
            input.read_exact(&mut magic)?;
            remaining -= 8;
            if &magic != MORE_MAGIC {
                bail!("corrupt state file trailer");
            }
            last_review = read_u64(&mut input, &mut remaining)? as i64;
            if read_flag(&mut input, &mut remaining, "times")? {
                unpack_times(&read_bytes(&mut input, &mut remaining)?, &mut times)?;
                has_times = times.len() as u64 == saved.reviews;
            }
        }
        let restored = (|| -> Result<()> {
            self.runtime.reset_warm_up_state();
            self.runtime.restore_warm_up_snapshot(RwkvWarmUpSnapshot {
                card_states,
                note_states,
                deck_states,
                preset_states,
                global_state,
            })?;
            self.runtime.restore_cache_state(&cache)?;
            Ok(())
        })();
        if let Err(err) = restored {
            // Runtime was reset; reset Sim metadata too so state stays consistent.
            let _ = self.reset();
            return Err(err);
        }
        self.pending.clear();
        self.pending_ids.clear();
        self.pending_previous.clear();
        self.state_replaced();
        self.book.day0 = saved.day0;
        self.reviews = saved.reviews;
        self.last_review = last_review;
        self.book.cards = saved.cards.into_iter().collect();
        if self.times.is_some() {
            self.times_complete = has_times || saved.reviews == 0;
            self.times = Some(if has_times { times } else { Vec::new() });
        }
        crate::collect_memory();
        Ok(json!({"op": "load", "reviews": self.reviews, "cards": self.book.cards.len()}))
    }

    /// Writes the state to the fork's store at `path`: everything the first
    /// time, afterwards what changed since the last checkpoint written there
    /// or read from there, unless `full` says otherwise.
    pub(crate) fn checkpoint(
        &mut self,
        path: &Path,
        full: Option<bool>,
        durable: bool,
    ) -> Result<serde_json::Value> {
        if cfg!(target_arch = "wasm32") {
            // (before the file at `path` is looked at: one that is not this
            // engine's would be removed)
            bail!("checkpoint is not available in the WebAssembly engine");
        }
        self.flush()?;
        let generation = self.generation();
        // One writer at a time; the one before may have been another file.
        self.runtime.finish_warm_up_state_checkpoints()?;
        let mut parent = None;
        let mut chain = 0;
        if path.exists() {
            let ours = generation_of(path).as_deref() == Some(generation.as_str());
            match &self.store {
                Some(store) if ours && store.path == path && self.tip(path)? == Some(store.segment) => {
                    parent = Some(store.segment);
                    chain = store.chain;
                }
                _ if ours => {}
                // another model's, or not a store at all
                _ => remove_store(path)?,
            }
        }
        let full = full.unwrap_or(false) || parent.is_none() || chain >= MAX_CHAIN;
        if full {
            parent = None;
            chain = 0;
        }
        let segment = self.runtime.write_warm_up_state_checkpoint(
            path.to_path_buf(),
            &generation,
            parent,
            self.last_review,
            self.reviews as i64,
            "",
            &self.model_key,
            &[],
            &[],
            &[],
            full,
            durable,
        )?;
        self.runtime.finish_warm_up_state_checkpoints()?;
        // From here the model's own record of what changed is empty. If the
        // engine's tables cannot be written the file is not a state to read
        // back, and neither is it something to add changes to.
        let times_saved = match (&self.store, parent) {
            (Some(store), Some(_)) => store.times_saved,
            _ => 0,
        };
        self.store = None;
        let times_saved = self
            .write_book(path, segment, parent, times_saved, durable)
            .with_context(|| format!("writing {}", path.display()))?;
        self.dirty_cards.clear();
        self.store = Some(Store {
            path: path.to_path_buf(),
            segment,
            chain: chain + 1,
            times_saved,
        });
        Ok(json!({
            "op": "checkpoint",
            "segment": segment,
            "full": full,
            "chain": chain + 1,
            "reviews": self.reviews,
            "cards": self.book.cards.len(),
            "bytes": std::fs::metadata(path)?.len(),
        }))
    }

    /// The segment the engine's tables in the file belong to.
    fn tip(&self, path: &Path) -> Result<Option<i64>> {
        let connection = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        let has_meta: bool = connection.query_row(
            "select count(*) from sqlite_master where name = 'engine_meta'",
            [],
            |row| row.get::<_, i64>(0).map(|count| count > 0),
        )?;
        if !has_meta {
            return Ok(None);
        }
        meta(&connection, "segment")
    }

    /// The engine's tables for the segment just written, and the segments
    /// before it reduced to what reading this one needs. One transaction:
    /// until it is through, the file reads as the checkpoint before.
    fn write_book(
        &self,
        path: &Path,
        segment: i64,
        parent: Option<i64>,
        times_saved: usize,
        durable: bool,
    ) -> Result<usize> {
        let mut connection = Connection::open(path)?;
        if !durable {
            connection.execute_batch("pragma synchronous = off;")?;
        }
        let transaction = connection.transaction()?;
        transaction.execute_batch(
            "create table if not exists engine_meta (key text primary key, value integer not null) without rowid;
             create table if not exists engine_cards (card integer primary key, note integer not null, deck integer not null, preset integer not null, last integer not null) without rowid;
             create table if not exists engine_times (chunk integer primary key, data blob not null);",
        )?;
        if parent.is_some() {
            // The segments before this one are read for their states only;
            // one left behind by a write that did not finish is not read.
            transaction.execute(
                "delete from segment_state_chunks where segment_id > ?1 and segment_id != ?2",
                params![parent, segment],
            )?;
            transaction.execute(
                "delete from segments where id > ?1 and id != ?2",
                params![parent, segment],
            )?;
            transaction.execute(
                "update segments set runtime_state = zeroblob(0) where id != ?1 and length(runtime_state) > 0",
                [segment],
            )?;
        } else {
            transaction.execute(
                "delete from segment_state_chunks where segment_id != ?1",
                [segment],
            )?;
            transaction.execute("delete from segments where id != ?1", [segment])?;
            transaction.execute("delete from engine_cards", [])?;
        }
        {
            let mut insert = transaction.prepare(
                "insert or replace into engine_cards (card, note, deck, preset, last) values (?, ?, ?, ?, ?)",
            )?;
            let mut delete = transaction.prepare("delete from engine_cards where card = ?")?;
            let mut put = |id: i64| -> Result<()> {
                match self.book.cards.get(&id) {
                    Some(card) => {
                        insert.execute(params![id, card.note, card.deck, card.preset, card.last])?
                    }
                    None => delete.execute([id])?,
                };
                Ok(())
            };
            if parent.is_some() {
                for &id in &self.dirty_cards {
                    put(id)?;
                }
            } else {
                for &id in self.book.cards.keys() {
                    put(id)?;
                }
            }
        }
        let mut saved = 0;
        match self.times.as_ref() {
            Some(times) if self.times_complete => {
                // whole rows before the first answer time not yet there stay
                let first = times_saved.min(times.len()) / TIMES_CHUNK;
                transaction.execute("delete from engine_times where chunk >= ?", [first as i64])?;
                let mut insert =
                    transaction.prepare("insert into engine_times (chunk, data) values (?, ?)")?;
                for (index, chunk) in times.chunks(TIMES_CHUNK).enumerate().skip(first) {
                    insert.execute(params![index as i64, pack_times(chunk)])?;
                }
                saved = times.len();
            }
            _ => {
                transaction.execute("delete from engine_times", [])?;
            }
        }
        {
            let mut put = transaction
                .prepare("insert or replace into engine_meta (key, value) values (?, ?)")?;
            for (key, value) in [
                ("format", BOOK_FORMAT),
                ("segment", segment),
                ("reviews", self.reviews as i64),
                ("last_review", self.last_review),
                ("cards", self.book.cards.len() as i64),
                (
                    "times",
                    if self.times.is_some() && self.times_complete {
                        saved as i64
                    } else {
                        -1
                    },
                ),
            ] {
                put.execute(params![key, value])?;
            }
        }
        transaction.commit()?;
        Ok(saved)
    }

    /// Reads the state back from the store at `path`.
    pub(crate) fn restore(&mut self, path: &Path) -> Result<serde_json::Value> {
        if cfg!(target_arch = "wasm32") {
            bail!("restore is not available in the WebAssembly engine");
        }
        if !path.exists() {
            bail!("no state at {}", path.display());
        }
        let generation = self.generation();
        match generation_of(path) {
            Some(found) if found == generation => {}
            Some(found) => bail!(
                "the state at {} was written for {found}, this run is {generation}: build it again from the review history",
                path.display()
            ),
            None => bail!(
                "{} is not a state the engine wrote with \"checkpoint\"",
                path.display()
            ),
        }
        self.runtime.finish_warm_up_state_checkpoints()?;
        let connection = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        let incomplete = || {
            format!(
                "the state at {} was not written to the end: build it again from the review history",
                path.display()
            )
        };
        let Some(segment) = self.tip(path)? else {
            bail!(incomplete());
        };
        if meta(&connection, "format")? != Some(BOOK_FORMAT) {
            bail!(
                "the state at {} is of a format this engine does not read: build it again from the review history",
                path.display()
            );
        }
        let reviews = meta(&connection, "reviews")?.with_context(incomplete)?;
        if reviews < 0 {
            bail!(incomplete());
        }
        let last_review = meta(&connection, "last_review")?.with_context(incomplete)?;
        let times_count = meta(&connection, "times")?.with_context(incomplete)?;
        if times_count >= 0 && times_count != reviews {
            bail!(incomplete());
        }
        let expected_cards = meta(&connection, "cards")?.with_context(incomplete)?;
        if expected_cards < 0 {
            bail!(incomplete());
        }
        let mut cards = std::collections::HashMap::with_capacity(
            usize::try_from(expected_cards).unwrap_or(0).min(1_000_000),
        );
        {
            let mut select =
                connection.prepare("select card, note, deck, preset, last from engine_cards")?;
            let mut rows = select.query([])?;
            while let Some(row) = rows.next()? {
                cards.insert(
                    row.get::<_, i64>(0)?,
                    CardInfo {
                        note: row.get(1)?,
                        deck: row.get(2)?,
                        preset: row.get(3)?,
                        last: row.get(4)?,
                    },
                );
            }
        }
        if cards.len() as i64 != expected_cards {
            bail!(incomplete());
        }
        let mut times = Vec::new();
        if times_count >= 0 && self.times.is_some() {
            times.reserve(usize::try_from(times_count).unwrap_or(0).min(10_000_000));
            let mut select = connection.prepare("select data from engine_times order by chunk")?;
            let mut rows = select.query([])?;
            while let Some(row) = rows.next()? {
                unpack_times(&row.get::<_, Vec<u8>>(0)?, &mut times)?;
            }
            if times.len() as i64 != times_count {
                bail!(incomplete());
            }
        }
        let mut chain = 0;
        let mut at = Some(segment);
        while let Some(id) = at {
            chain += 1;
            at = connection
                .query_row("select parent_id from segments where id = ?", [id], |row| {
                    row.get::<_, Option<i64>>(0)
                })
                .optional()?
                .with_context(incomplete)?;
            if chain > 1_000_000 {
                bail!(incomplete());
            }
        }
        drop(connection);
        // The fork's function replaces the model's state only when it has
        // read all of it.
        self.runtime
            .restore_warm_up_state_checkpoint(path.to_path_buf(), &generation, segment)?;
        self.state_replaced();
        self.book.cards = cards;
        self.reviews = reviews as u64;
        self.last_review = last_review;
        let mut times_saved = 0;
        if self.times.is_some() {
            self.times_complete = times_count >= 0 || reviews == 0;
            times_saved = times.len();
            self.times = Some(times);
        }
        self.store = Some(Store {
            path: path.to_path_buf(),
            segment,
            chain,
            times_saved,
        });
        crate::collect_memory();
        Ok(json!({
            "op": "restore",
            "segment": segment,
            "reviews": self.reviews,
            "cards": self.book.cards.len(),
            "last_review": self.last_review,
        }))
    }
}
