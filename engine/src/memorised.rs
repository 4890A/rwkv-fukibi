// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Day-by-day replay: the recall of every card on every past day, as the
//! fork's Memorised history has it (`_compute_rwkv_memorised_history` in
//! `qt/aqt/rwkv_scheduler.py`). The reviews of a day are added, then every
//! card reviewed so far is asked about at that day, with the fork's inputs
//! for that question (`_packed_review_input_row` with `query_day`).

use std::collections::hash_map::Entry;
use std::collections::HashMap;
use std::fs::File;
use std::io::BufWriter;
use std::io::Write;
use std::path::PathBuf;

use anki::rwkv::ReviewInput;
use anyhow::bail;
use anyhow::Result;
use serde_json::json;

use crate::run::Sim;

const MEMORISED_MAGIC: &[u8; 8] = b"RWKVMEM1";

struct Series {
    card: i64,
    /// The card as its last review had it.
    note: Option<i64>,
    deck: Option<i64>,
    preset: Option<i64>,
    kind: Option<i64>,
    /// The day of its last review.
    last: i64,
    /// The first day there is a value for.
    start: i64,
    /// A value a day: recall as the fork stores it, 0 to 65,535.
    values: Vec<u16>,
}

pub(crate) struct Memorised {
    path: PathBuf,
    /// Days up to this one are replayed but not asked about: the caller has
    /// them from an earlier run.
    skip_through: Option<i64>,
    first_day: Option<i64>,
    /// The day of the last review read.
    day: Option<i64>,
    /// The last day every card was asked about.
    completed: Option<i64>,
    /// Dense card series indexed by `index_of[&card_id]`.
    series: Vec<Series>,
    index_of: HashMap<i64, usize>,
    /// Indices into `series` sorted by card id.
    order: Vec<usize>,
    /// Reused per-day query buffer.
    inputs: Vec<ReviewInput>,
    sorted: bool,
    cancelled: bool,
}

impl Sim {
    pub(crate) fn memorised_begin(
        &mut self,
        path: PathBuf,
        skip_through: Option<i64>,
    ) -> Result<serde_json::Value> {
        self.flush()?;
        if self.reviews != 0 || !self.book.cards.is_empty() {
            bail!(
                "the days are replayed from the first review: this engine already has {}",
                self.reviews
            );
        }
        self.memorised = Some(Memorised {
            path,
            skip_through,
            first_day: None,
            day: None,
            completed: None,
            series: Vec::new(),
            index_of: HashMap::new(),
            order: Vec::new(),
            inputs: Vec::new(),
            sorted: true,
            cancelled: false,
        });
        Ok(json!({"op": "memorised_begin"}))
    }

    /// A review read between `memorised_begin` and `memorised_end`, before
    /// it is added. False: it is not to be added (the replay was cancelled).
    pub(crate) fn memorised_review(&mut self, input: &ReviewInput) -> Result<bool> {
        let day = input.day_offset.unwrap_or(0);
        let memorised = self.memorised.as_ref().expect("checked by the caller");
        if memorised.cancelled {
            return Ok(false);
        }
        if let Some(current) = memorised.day {
            if day < current {
                bail!("day {day} after day {current}: the reviews must come in the order of their days");
            }
            if day > current {
                self.memorised_days(current, day.saturating_sub(1), None)?;
            }
        }
        let memorised = self.memorised.as_mut().expect("checked by the caller");
        if memorised.cancelled {
            return Ok(false);
        }
        memorised.day = Some(day);
        memorised.first_day.get_or_insert(day);
        match memorised.index_of.entry(input.card_id) {
            Entry::Occupied(entry) => {
                let series = &mut memorised.series[*entry.get()];
                series.note = input.note_id;
                series.deck = input.deck_id;
                series.preset = input.preset_id;
                series.kind = input.card_type;
                series.last = day;
            }
            Entry::Vacant(entry) => {
                let idx = memorised.series.len();
                entry.insert(idx);
                memorised.series.push(Series {
                    card: input.card_id,
                    note: input.note_id,
                    deck: input.deck_id,
                    preset: input.preset_id,
                    kind: input.card_type,
                    last: day,
                    start: day,
                    values: Vec::new(),
                });
                memorised.order.push(idx);
                memorised.sorted = false;
            }
        }
        Ok(true)
    }

    /// Adds the reviews read so far (those of the day `from`) and asks about
    /// every card at each day from `from` to `through`.
    fn memorised_days(
        &mut self,
        from: i64,
        through: i64,
        mut progress: Option<&mut dyn Write>,
    ) -> Result<()> {
        self.flush()?;
        let mut memorised = self.memorised.take().expect("checked by the caller");
        let result = (|| -> Result<()> {
            if !memorised.sorted {
                let series = &memorised.series;
                memorised.order.sort_unstable_by_key(|&idx| series[idx].card);
                memorised.sorted = true;
            }
            let total_days = through.saturating_sub(from).saturating_add(1);
            for day in from..=through {
                if crate::cancel_requested(&self.cancel) {
                    memorised.cancelled = true;
                    break;
                }
                if memorised.skip_through.is_some_and(|skip| day <= skip) {
                    memorised.completed = Some(day);
                    continue;
                }
                memorised.inputs.clear();
                memorised.inputs.reserve(memorised.order.len());
                for &idx in &memorised.order {
                    let series = &memorised.series[idx];
                    let elapsed_days = day.saturating_sub(series.last).max(0);
                    memorised.inputs.push(ReviewInput {
                        card_id: series.card,
                        note_id: series.note,
                        deck_id: series.deck,
                        preset_id: series.preset,
                        is_query: true,
                        ease: None,
                        duration_millis: None,
                        card_type: series.kind,
                        day_offset: Some(day),
                        current_elapsed_days: Some(elapsed_days),
                        current_elapsed_seconds: Some(elapsed_days.saturating_mul(86_400)),
                        target_retentions: [None; 4],
                        enforce_grade_order: true,
                        show_millis: None,
                    });
                }
                let recalls = self.recall(&memorised.inputs)?;
                for (&idx, recall) in memorised.order.iter().zip(recalls) {
                    let series = &mut memorised.series[idx];
                    if series.values.is_empty() {
                        series.start = day;
                    }
                    // As the fork: round(min(max(p, 0), 1) * 65535), halves
                    // to the even number.
                    let value = if recall.is_nan() {
                        0.0
                    } else {
                        (f64::from(recall).clamp(0.0, 1.0) * 65_535.0).round_ties_even()
                    };
                    series.values.push(value as u16);
                }
                memorised.completed = Some(day);
                if let Some(out) = progress.as_mut() {
                    let current_day = day.saturating_sub(from).saturating_add(1);
                    writeln!(
                        out,
                        "{}",
                        json!({"op": "progress", "of": "memorised_end", "current": current_day, "total": total_days})
                    )?;
                    out.flush()?;
                }
            }
            Ok(())
        })();
        self.memorised = Some(memorised);
        result
    }

    /// Asks about the days from the last review's to `last_day` and writes
    /// every card's values to the file named at the beginning. `stop`: writes
    /// what there is, without asking about more days.
    pub(crate) fn memorised_end(
        &mut self,
        last_day: i64,
        stop: bool,
        out: &mut dyn Write,
    ) -> Result<serde_json::Value> {
        let Some(memorised) = self.memorised.as_mut() else {
            bail!("memorised_end without memorised_begin");
        };
        // The caller did not send all the reviews: the days asked about so
        // far are what there is.
        memorised.cancelled |= stop;
        if let (Some(day), false) = (memorised.day, memorised.cancelled) {
            if last_day < day {
                bail!("the last day asked for, {last_day}, is before the last review's, {day}");
            }
            self.memorised_days(day, last_day, Some(out))?;
        }
        let memorised = self.memorised.take().expect("checked above");
        if memorised.cancelled && !self.pending.is_empty() {
            let pending = std::mem::take(&mut self.pending);
            self.pending_ids.clear();
            let previous = std::mem::take(&mut self.pending_previous);
            for (input, prev) in pending.into_iter().zip(previous).rev() {
                crate::predict::restore_card(&mut self.book, input.card_id, prev);
            }
        }
        let first_day = memorised.first_day.unwrap_or(last_day);
        let completed = match memorised.day {
            // no reviews: nothing to ask about
            None if !memorised.cancelled => Some(last_day),
            _ => memorised.completed,
        };
        let mut cards: Vec<&Series> = memorised
            .series
            .iter()
            .filter(|series| !series.values.is_empty())
            .collect();
        cards.sort_unstable_by_key(|series| series.card);
        let mut file = BufWriter::with_capacity(1 << 20, File::create(&memorised.path)?);
        file.write_all(MEMORISED_MAGIC)?;
        file.write_all(&first_day.to_le_bytes())?;
        file.write_all(&last_day.to_le_bytes())?;
        file.write_all(&completed.unwrap_or(first_day.saturating_sub(1)).to_le_bytes())?;
        file.write_all(&(cards.len() as u64).to_le_bytes())?;
        let mut values = 0;
        let mut packed: Vec<u8> = Vec::new();
        for series in &cards {
            file.write_all(&series.card.to_le_bytes())?;
            file.write_all(&series.note.unwrap_or(0).to_le_bytes())?;
            file.write_all(&series.start.to_le_bytes())?;
            file.write_all(&(series.values.len() as u64).to_le_bytes())?;
            packed.clear();
            packed.reserve(series.values.len() * 2);
            for &value in &series.values {
                packed.extend_from_slice(&value.to_le_bytes());
            }
            file.write_all(&packed)?;
            values += series.values.len();
        }
        file.flush()?;
        let path = memorised.path.clone();
        let card_count = cards.len();
        drop(cards);
        drop(packed);
        drop(memorised);
        crate::collect_memory();
        Ok(json!({
            "op": "memorised_end",
            "path": path,
            "first_day": first_day,
            "last_day": last_day,
            "completed_through_day": completed,
            "complete": completed == Some(last_day),
            "cards": card_count,
            "values": values,
        }))
    }
}
