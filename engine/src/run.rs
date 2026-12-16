// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The engine's state, its bookkeeping of cards, the requests of the first
//! protocol (`review`, `query`, `save`, `load`, `stats`, `reset`) and the
//! loop that reads requests.

use std::collections::HashMap;
use std::collections::HashSet;
use std::collections::VecDeque;
use std::fs::File;
use std::io::BufRead;
use std::io::BufReader;
use std::io::BufWriter;
use std::io::Write;
use std::path::Path;
use std::path::PathBuf;
use std::sync::atomic::AtomicUsize;
use std::sync::atomic::Ordering;
use std::sync::mpsc::sync_channel;
use std::sync::Arc;
use std::time::Instant;

use anki::rwkv::AnswerTimeHistory;
use anki::rwkv::ModelKind;
use anki::rwkv::ReviewInput;
use anki::rwkv::RwkvRuntime;
use anki::rwkv::StatePrecision;
use anyhow::anyhow;
use anyhow::bail;
use anyhow::Context;
use anyhow::Result;
use serde::Deserialize;
use serde::Deserializer;
use serde::Serialize;
use serde_json::json;

use crate::day_offset;
use crate::memorised::Memorised;
use crate::predict::Frame;
use crate::store::Store;
use crate::Args;
use crate::KINDS;

/// As the app loads the model: these only shape interval outputs, and a
/// request's own targets replace the first.
const MODEL_TARGET_RETENTION: f32 = 0.9;
const MODEL_MAX_INTERVAL_DAYS: u32 = 36_500;
/// Reviews are added to the model state this many at a time (the app's
/// replay step).
#[cfg(not(target_arch = "wasm32"))]
const REVIEW_BATCH: usize = 16_384;
/// The WebAssembly engine's memory only ever grows, so what a batch needs
/// while it is replayed stays held, and a phone's web view has little to
/// give. Measured (20,000 cards, 160,000 reviews, `compact_lowrank`): 318 MiB
/// held with batches of 16,384, 130 MiB with 4,096, 71 MiB with 1,024, in the
/// same time.
#[cfg(target_arch = "wasm32")]
const REVIEW_BATCH: usize = 1_024;
pub(crate) const QUERY_BATCH: usize = 2_048;
/// Up to this many reviews added at once are kept so that each can be taken
/// back: answers given while reviewing come one or two at a time.
const FRAMED_BATCH: usize = 8;
/// The version of the line protocol, as `hello` reports it.
const PROTOCOL: u32 = 2;
const OPERATIONS: &[&str] = &[
    "review",
    "query",
    "save",
    "load",
    "stats",
    "reset",
    "hello",
    "predict",
    "after",
    "answer_times",
    "answer_time_features",
    "answer_history",
    "answer",
    "undo",
    "checkpoint",
    "restore",
    "memorised_begin",
    "memorised_end",
    "history_predictions",
    "simulate_workload",
    "compare_workloads",
    "forecast_workload",
    "forecast_instant_workload",
    "cancel",
];
/// Requests the WebAssembly engine does not have: `checkpoint` and `restore`
/// need SQLite, and the fork's instant forecast its queue builder; neither
/// is built for it (engine/wasm). They are left out of what `hello` names
/// and fail before anything is touched.
#[cfg(target_arch = "wasm32")]
const UNAVAILABLE: &[&str] = &["checkpoint", "restore", "forecast_instant_workload"];
#[cfg(not(target_arch = "wasm32"))]
const UNAVAILABLE: &[&str] = &[];

/// The requests this engine answers.
fn operations() -> Vec<&'static str> {
    OPERATIONS
        .iter()
        .copied()
        .filter(|op| !UNAVAILABLE.contains(op))
        .collect()
}

/// What this engine can do beyond the requests it names: `predict_fields`,
/// a `predict` asked for some of its values (`"fields"`), worked out from
/// the question alone where those are curve recall, interval and S90.
const CAPABILITIES: &[&str] = &["predict_fields"];

/// What `history` writes as meta.json.
#[derive(Serialize, Deserialize, Default)]
pub(crate) struct Meta {
    /// When day 0 of the collection starts, in seconds since the epoch.
    pub day0: i64,
    /// The options preset of each deck.
    pub deck_presets: HashMap<i64, i64>,
    pub default_preset: i64,
    #[serde(default)]
    pub about: serde_json::Value,
}

/// A kind or state, by name (see `KINDS`) or number.
#[derive(Deserialize, Clone)]
#[serde(untagged)]
pub(crate) enum Kind {
    Name(String),
    Code(i64),
}

impl Kind {
    pub(crate) fn code(&self) -> Result<i64> {
        match self {
            Kind::Code(code) if (0..KINDS.len() as i64).contains(code) => Ok(*code),
            Kind::Code(code) => bail!("unknown kind {code}"),
            Kind::Name(name) => KINDS
                .iter()
                .position(|kind| kind == name)
                .map(|code| code as i64)
                .ok_or_else(|| anyhow!("unknown kind {name:?}; one of {KINDS:?}")),
        }
    }
}

/// `null` told apart from a field that is not there: absent is `None`,
/// `null` is `Some(None)`.
fn nullable<'de, D, T>(deserializer: D) -> Result<Option<Option<T>>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::<T>::deserialize(deserializer).map(Some)
}

/// The time inputs of the query that goes with a replayed review (`answer`
/// with `record` `query_before` or `query_after`).
#[derive(Deserialize, Clone)]
pub(crate) struct ReplayQuery {
    pub day: Option<i64>,
    pub elapsed_days: Option<i64>,
    pub elapsed_seconds: Option<i64>,
}

#[derive(Deserialize, Clone)]
pub(crate) struct ReviewLine {
    pub card: i64,
    pub note: Option<i64>,
    pub deck: Option<i64>,
    pub preset: Option<i64>,
    /// When it was answered, in milliseconds since the epoch.
    pub t: i64,
    pub rating: u8,
    pub ms: Option<i64>,
    pub kind: Option<Kind>,
    /// The review's id in the predictions file and in undo; `t` if absent.
    pub id: Option<i64>,
    /// When the card was made (milliseconds); the card id if absent.
    pub created: Option<i64>,
    // The model's time inputs, if they should not be derived from `t`.
    pub day_offset: Option<i64>,
    pub elapsed_days: Option<i64>,
    pub elapsed_seconds: Option<i64>,
    pub query: Option<ReplayQuery>,
    /// False: an answer without an answer time (`ms` left out), as the
    /// answers the model tries by itself for `predict` and `after` are.
    pub timed: Option<bool>,
}

/// A card in a request that asks about cards: what identifies it for the
/// model, the inputs that replace the ones the engine would work out, and for
/// the workload requests what else the fork's functions take for a card.
#[derive(Deserialize, Default)]
pub(crate) struct CardSpec {
    pub card: i64,
    pub note: Option<i64>,
    pub deck: Option<i64>,
    pub preset: Option<i64>,
    pub state: Option<Kind>,
    pub created: Option<i64>,
    /// The model's day input (`day_offset`), if not the day of `t`.
    pub day: Option<i64>,
    #[serde(default, deserialize_with = "nullable")]
    pub elapsed_days: Option<Option<i64>>,
    #[serde(default, deserialize_with = "nullable")]
    pub elapsed_seconds: Option<Option<i64>>,
    /// The target retention for all four answers, or one for each.
    pub target: Option<f32>,
    pub targets: Option<[Option<f32>; 4]>,
    pub enforce_grade_order: Option<bool>,
    // Workloads (the fork's `RwkvWorkloadSimulationInput` and what the
    // comparison and the forecasts add to it).
    pub ivl: Option<i64>,
    pub factor: Option<i64>,
    pub reps: Option<i64>,
    pub lapses: Option<i64>,
    #[serde(default, deserialize_with = "nullable")]
    pub due_day: Option<Option<i64>>,
    pub fsrs_memory: Option<(f32, f32, f32)>,
    #[serde(default)]
    pub fsrs_parameters: Vec<f32>,
    pub historical_retention: Option<f32>,
    pub group: Option<i64>,
    pub desired_retention: Option<f32>,
    pub scheduler: Option<String>,
    pub intervening_reviews: Option<u32>,
    pub queue: Option<i32>,
    pub learning_due_millis: Option<i64>,
    pub remaining_steps: Option<u32>,
    pub new_position: Option<u32>,
    pub fsrs_enabled: Option<bool>,
    pub instant_enabled: Option<bool>,
    pub last_kind_and_grade: Option<(i64, i64)>,
}

#[derive(Deserialize)]
#[serde(untagged)]
pub(crate) enum QueryCard {
    Id(i64),
    Full(Box<CardSpec>),
}

#[derive(Deserialize)]
#[serde(untagged)]
pub(crate) enum QueryCards {
    /// "all": every card that has a review.
    All(String),
    List(Vec<QueryCard>),
}

/// `query` and the requests of the second protocol that ask about cards at a
/// time (`predict`, `after`, `answer_times`).
#[derive(Deserialize)]
pub(crate) struct QueryLine {
    pub cards: QueryCards,
    pub t: i64,
    /// The state of the cards that do not carry their own.
    pub state: Option<Kind>,
    /// The targets of the cards that do not carry their own.
    pub target: Option<f32>,
    pub targets: Option<[Option<f32>; 4]>,
    pub enforce_grade_order: Option<bool>,
    /// `after`: seconds after the answer.
    pub offsets: Option<Vec<i64>>,
    /// `predict`: the values asked for, if not all.
    pub fields: Option<Vec<String>>,
    /// `query`: with the arithmetic that is fastest here rather than the one
    /// that reproduces the fork's on Windows (the WebAssembly engine; the
    /// program has one arithmetic and ignores it). The state is not touched:
    /// a query read from an exact state differs from the exact query by a
    /// unit in the last place, for the caller to check where it matters.
    pub fast: Option<bool>,
}

/// How predictions are taken while reviews are added (`answer`).
#[derive(Deserialize, Clone, Copy, Default, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Record {
    #[default]
    None,
    Before,
    After,
    QueryBefore,
    QueryAfter,
}

fn yes() -> bool {
    true
}

#[derive(Deserialize)]
pub(crate) struct AnswerLine {
    pub reviews: Vec<ReviewLine>,
    #[serde(default = "yes")]
    pub undo: bool,
    #[serde(default)]
    pub record: Record,
}

/// The request's name, read before the request itself.
#[derive(Deserialize)]
struct Op<'a> {
    #[serde(borrow)]
    op: std::borrow::Cow<'a, str>,
}

#[derive(Deserialize)]
struct PathLine {
    path: PathBuf,
}

#[derive(Deserialize)]
struct CardsLine {
    cards: Vec<i64>,
}

#[derive(Deserialize)]
struct AnswerHistoryLine {
    history: Vec<(i64, i64, i64)>,
}

#[derive(Deserialize)]
struct UndoLine {
    ids: Option<Vec<i64>>,
    count: Option<usize>,
}

#[derive(Deserialize)]
struct CheckpointLine {
    path: PathBuf,
    full: Option<bool>,
    durable: Option<bool>,
}

#[derive(Deserialize)]
struct MemorisedBeginLine {
    path: PathBuf,
    skip_through: Option<i64>,
}

#[derive(Deserialize)]
struct MemorisedEndLine {
    last_day: i64,
    #[serde(default)]
    stop: bool,
}

#[derive(Deserialize)]
struct HistoryPredictionsLine {
    reviews: Vec<ReviewLine>,
}

#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Debug)]
pub(crate) struct CardInfo {
    pub note: i64,
    pub deck: i64,
    pub preset: i64,
    /// The time of its last review, in milliseconds.
    pub last: i64,
}

/// What the engine keeps beside the model's own state to turn a request into
/// the model's inputs.
pub(crate) struct Book {
    pub day0: i64,
    pub deck_presets: HashMap<i64, i64>,
    pub default_preset: i64,
    pub cards: HashMap<i64, CardInfo>,
}

fn looks_like_millis(id: i64, before: i64) -> bool {
    id > 100_000_000_000 && id <= before
}

impl Book {
    /// The model's input for an answer, and the card as it was known before.
    /// The card's entry is brought up to the answer.
    pub(crate) fn review_input(
        &mut self,
        line: &ReviewLine,
    ) -> Result<(ReviewInput, Option<CardInfo>)> {
        if !(1..=4).contains(&line.rating) {
            bail!("rating must be 1 to 4");
        }
        // The model reads the answer time; a missing one must not pass for
        // an instant answer.
        let duration = match (line.ms, line.timed) {
            (Some(duration), _) => Some(duration),
            // as the model's own what-if answers
            (None, Some(false)) => None,
            (None, _) => bail!("a review needs \"ms\", the time taken to answer"),
        };
        let known = self.cards.get(&line.card).copied();
        let note = line
            .note
            .or(known.map(|card| card.note))
            .ok_or_else(|| anyhow!("the first review of card {} needs \"note\"", line.card))?;
        let deck = line
            .deck
            .or(known.map(|card| card.deck))
            .ok_or_else(|| anyhow!("the first review of card {} needs \"deck\"", line.card))?;
        let preset = line
            .preset
            .or_else(|| self.deck_presets.get(&deck).copied())
            .or(known.map(|card| card.preset))
            .unwrap_or(self.default_preset);
        let kind = match &line.kind {
            Some(kind) => kind.code()?,
            None if known.is_some() => 2,
            None => 0,
        };
        let day = line
            .day_offset
            .unwrap_or_else(|| day_offset(line.t, self.day0));
        // As the history walk: from the card's previous review; for the
        // first answer of a new card, from when the card was made; otherwise
        // unknown.
        let (elapsed_days, elapsed_seconds) = if let Some(known) = known {
            (
                day.saturating_sub(day_offset(known.last, self.day0)).max(0),
                (line.t.saturating_sub(known.last) / 1000).max(0),
            )
        } else {
            let created = line
                .created
                .or_else(|| looks_like_millis(line.card, line.t).then_some(line.card));
            match created {
                Some(created) if kind == 0 => {
                    let seconds = (line.t.saturating_sub(created) / 1000).max(0);
                    (seconds / 86_400, seconds)
                }
                _ => (-1, -1),
            }
        };
        self.cards.insert(
            line.card,
            CardInfo {
                note,
                deck,
                preset,
                last: line.t,
            },
        );
        Ok((
            ReviewInput {
                card_id: line.card,
                note_id: Some(note),
                deck_id: Some(deck),
                preset_id: Some(preset),
                is_query: false,
                ease: Some(line.rating),
                duration_millis: duration,
                card_type: Some(kind),
                day_offset: Some(day),
                current_elapsed_days: Some(line.elapsed_days.unwrap_or(elapsed_days)),
                current_elapsed_seconds: Some(line.elapsed_seconds.unwrap_or(elapsed_seconds)),
                target_retentions: [None; 4],
                enforce_grade_order: true,
                show_millis: Some(line.t.saturating_sub(duration.unwrap_or(0).max(0))),
            },
            known,
        ))
    }

    /// The model's input for a question about a card at the time `t`, or
    /// nothing for a card without a review that comes without note and deck.
    fn query_input(
        &self,
        spec: &CardSpec,
        t: i64,
        defaults: &QueryDefaults,
    ) -> Result<Option<ReviewInput>> {
        let id = spec.card;
        let known = self.cards.get(&id).copied();
        let (Some(note), Some(deck)) = (
            spec.note.or(known.map(|card| card.note)),
            spec.deck.or(known.map(|card| card.deck)),
        ) else {
            return Ok(None);
        };
        let preset = spec
            .preset
            .or_else(|| self.deck_presets.get(&deck).copied())
            .or(known.map(|card| card.preset))
            .unwrap_or(self.default_preset);
        let state = spec
            .state
            .as_ref()
            .map(Kind::code)
            .transpose()?
            .or(defaults.state)
            .unwrap_or(if known.is_some() { 2 } else { 0 });
        let day = spec.day.unwrap_or_else(|| day_offset(t, self.day0));
        // Calendar-day difference from the day rollover for every reviewed state
        // (including Learning, matching build.124 dcd0f3fcf); a new card counts
        // from when it was made.
        let (mut elapsed_days, mut elapsed_seconds) = match known {
            Some(known) => {
                let seconds = (t.saturating_sub(known.last) / 1000).max(0);
                let days = day.saturating_sub(day_offset(known.last, self.day0)).max(0);
                (Some(days), Some(seconds))
            }
            None => {
                let created = spec
                    .created
                    .or_else(|| looks_like_millis(id, t).then_some(id));
                match created {
                    Some(created) => {
                        let seconds = (t.saturating_sub(created) / 1000).max(0);
                        (Some(seconds / 86_400), Some(seconds))
                    }
                    None => (None, None),
                }
            }
        };
        if let Some(given) = spec.elapsed_days {
            elapsed_days = given;
        }
        if let Some(given) = spec.elapsed_seconds {
            elapsed_seconds = given;
        }
        let target_retentions = match (spec.targets, spec.target) {
            (Some(targets), _) => targets,
            (None, Some(target)) => [Some(target); 4],
            (None, None) => defaults.targets,
        };
        Ok(Some(ReviewInput {
            card_id: id,
            note_id: Some(note),
            deck_id: Some(deck),
            preset_id: Some(preset),
            is_query: true,
            ease: None,
            duration_millis: None,
            card_type: Some(state),
            day_offset: Some(day),
            current_elapsed_days: elapsed_days,
            current_elapsed_seconds: elapsed_seconds,
            target_retentions,
            enforce_grade_order: spec
                .enforce_grade_order
                .unwrap_or(defaults.enforce_grade_order),
            show_millis: Some(t),
        }))
    }

    /// Fast path for bare card ids (no per-card overrides): avoids allocating
    /// a `CardSpec` per card.
    fn query_input_id(
        &self,
        id: i64,
        t: i64,
        day: i64,
        defaults: &QueryDefaults,
    ) -> Option<ReviewInput> {
        let known = self.cards.get(&id).copied()?;
        let preset = self
            .deck_presets
            .get(&known.deck)
            .copied()
            .unwrap_or(known.preset);
        let state = defaults.state.unwrap_or(2);
        let seconds = (t.saturating_sub(known.last) / 1000).max(0);
        let days = day.saturating_sub(day_offset(known.last, self.day0)).max(0);
        Some(ReviewInput {
            card_id: id,
            note_id: Some(known.note),
            deck_id: Some(known.deck),
            preset_id: Some(preset),
            is_query: true,
            ease: None,
            duration_millis: None,
            card_type: Some(state),
            day_offset: Some(day),
            current_elapsed_days: Some(days),
            current_elapsed_seconds: Some(seconds),
            target_retentions: defaults.targets,
            enforce_grade_order: defaults.enforce_grade_order,
            show_millis: Some(t),
        })
    }
}

pub(crate) struct QueryDefaults {
    pub state: Option<i64>,
    pub targets: [Option<f32>; 4],
    pub enforce_grade_order: bool,
}

/// The cards of a request as the model's inputs.
pub(crate) struct Built {
    /// The cards as they were asked for, one entry each.
    pub specs: Vec<CardSpec>,
    /// For each of them, its place in `inputs`: a card asked for twice has
    /// one input, a card the engine cannot place has none.
    pub slots: Vec<Option<usize>>,
    pub inputs: Vec<ReviewInput>,
    /// For each input, the place in `specs` it was made from.
    pub spec_of: Vec<usize>,
}

impl Built {
    pub(crate) fn card_ids(&self) -> Vec<i64> {
        self.specs.iter().map(|spec| spec.card).collect()
    }

    /// One value for each card asked for, from one value for each input.
    pub(crate) fn column<T: Clone>(&self, values: &[T]) -> Vec<Option<T>> {
        self.slots
            .iter()
            .map(|slot| slot.map(|slot| values[slot].clone()))
            .collect()
    }
}

/// Answers given since a point, kept so that they can be taken back.
pub(crate) struct Sim {
    pub runtime: RwkvRuntime,
    initial_cache: Vec<u8>,
    pub model_key: String,
    about: serde_json::Value,
    pub book: Book,
    pub target: f32,
    pub pending: Vec<ReviewInput>,
    pub pending_ids: Vec<i64>,
    /// The cards of `pending` as they were known before their reviews.
    pub pending_previous: Vec<Option<CardInfo>>,
    pub reviews: u64,
    pub queries: u64,
    /// The id of the last review added.
    pub last_review: i64,
    predictions: Option<BufWriter<File>>,
    // The second protocol.
    /// The answers that can be taken back, oldest first.
    pub frames: VecDeque<Frame>,
    pub max_frames: usize,
    /// Card, rating and answer time of every review, if the model has an
    /// answer-time head: what its history features are made from.
    pub times: Option<Vec<(i64, u8, i32)>>,
    /// False when the state came from somewhere that did not have `times`.
    pub times_complete: bool,
    /// `times` as the fork's features see it; made again when needed.
    pub time_history: Option<AnswerTimeHistory>,
    /// The checkpoint file the state was last written to or read from.
    pub store: Option<Store>,
    /// What changed in `book.cards` since then.
    pub dirty_cards: HashSet<i64>,
    pub memorised: Option<Memorised>,
    pub cancel: Arc<AtomicUsize>,
}

impl Sim {
    fn review(&mut self, line: ReviewLine) -> Result<()> {
        let (input, previous) = self.book.review_input(&line)?;
        if self.memorised.is_some() {
            match self.memorised_review(&input) {
                Ok(true) => {}
                Ok(false) => {
                    crate::predict::restore_card(&mut self.book, input.card_id, previous);
                    return Ok(());
                }
                Err(err) => {
                    crate::predict::restore_card(&mut self.book, input.card_id, previous);
                    return Err(err);
                }
            }
        }
        self.pending.push(input);
        self.pending_ids.push(line.id.unwrap_or(line.t));
        self.pending_previous.push(previous);
        if self.pending.len() >= REVIEW_BATCH {
            self.flush()?;
        }
        Ok(())
    }

    /// What the engine itself keeps of a review that is about to be added.
    pub(crate) fn note_review(&mut self, input: &ReviewInput, id: i64) {
        self.note_review_fields(input.card_id, input.ease, input.duration_millis, id);
    }

    pub(crate) fn note_review_fields(
        &mut self,
        card_id: i64,
        ease: Option<u8>,
        duration_millis: Option<i64>,
        id: i64,
    ) {
        self.reviews += 1;
        self.last_review = id;
        self.dirty_cards.insert(card_id);
        if let Some(times) = self.times.as_mut() {
            let rating = ease.unwrap_or(0);
            let duration = duration_millis.unwrap_or(0).clamp(0, i32::MAX as i64);
            times.push((card_id, rating, duration as i32));
            if let Some(history) = self.time_history.as_mut() {
                history.push(card_id, rating as i64, duration);
            }
        }
    }

    /// Adds the reviews read so far to the model state. A few at a time, as
    /// answers come while reviewing, each can be taken back (`undo`); a
    /// replay of many cannot, nor can what was added before it.
    pub(crate) fn flush(&mut self) -> Result<()> {
        if self.pending.is_empty() {
            return Ok(());
        }
        let inputs = std::mem::take(&mut self.pending);
        let ids = std::mem::take(&mut self.pending_ids);
        let previous = std::mem::take(&mut self.pending_previous);
        let record = self.predictions.is_some();
        if self.max_frames > 0 && inputs.len() <= FRAMED_BATCH && self.memorised.is_none() {
            let how = if record { Record::Before } else { Record::None };
            for index in 0..inputs.len() {
                let id = ids[index];
                let prev = previous[index];
                match self.answer_one(id, &inputs[index], None, prev, how) {
                    Ok(recall) => {
                        if let (Some(out), Some(recall)) = (self.predictions.as_mut(), recall) {
                            writeln!(out, "{},{},{}", id, inputs[index].card_id, recall)?;
                        }
                    }
                    Err(err) => {
                        // Restore cards from the failed and unapplied items in reverse order.
                        for j in (index..inputs.len()).rev() {
                            crate::predict::restore_card(
                                &mut self.book,
                                inputs[j].card_id,
                                previous[j],
                            );
                        }
                        return Err(err);
                    }
                }
            }
            return Ok(());
        }
        let meta: Vec<(i64, Option<u8>, Option<i64>)> = inputs
            .iter()
            .map(|input| (input.card_id, input.ease, input.duration_millis))
            .collect();
        let batch_len = inputs.len();
        let recorded = match self.runtime.warm_up_reviews(inputs, record) {
            Ok(recorded) => recorded,
            Err(err) => {
                for ((card_id, _, _), prev) in meta.into_iter().zip(previous).rev() {
                    crate::predict::restore_card(&mut self.book, card_id, prev);
                }
                return Err(err.into());
            }
        };
        self.frames.clear();
        for ((card_id, ease, duration_millis), id) in meta.iter().zip(&ids) {
            self.note_review_fields(*card_id, *ease, *duration_millis, *id);
        }
        if let Some(out) = self.predictions.as_mut() {
            for (index, recall) in recorded {
                if recall.is_finite() {
                    writeln!(out, "{},{},{}", ids[index], meta[index].0, recall)?;
                }
            }
        }
        if batch_len >= 1_024 {
            crate::collect_memory();
        }
        Ok(())
    }

    /// The cards of a request as the model's inputs, each card once.
    pub(crate) fn build(
        &self,
        cards: QueryCards,
        t: i64,
        defaults: &QueryDefaults,
    ) -> Result<Built> {
        let specs: Vec<CardSpec> = match cards {
            QueryCards::List(cards) => cards
                .into_iter()
                .map(|card| match card {
                    QueryCard::Id(card) => CardSpec {
                        card,
                        ..Default::default()
                    },
                    QueryCard::Full(spec) => *spec,
                })
                .collect(),
            QueryCards::All(word) if word == "all" => {
                let mut ids: Vec<i64> = self.book.cards.keys().copied().collect();
                ids.sort_unstable();
                ids.into_iter()
                    .map(|card| CardSpec {
                        card,
                        ..Default::default()
                    })
                    .collect()
            }
            QueryCards::All(word) => bail!("\"cards\" must be a list or \"all\", not {word:?}"),
        };
        // each card once: the model refuses an id given twice
        let mut slot_of: HashMap<i64, usize> = HashMap::with_capacity(specs.len());
        let mut inputs: Vec<ReviewInput> = Vec::with_capacity(specs.len());
        let mut spec_of = Vec::with_capacity(specs.len());
        let mut slots: Vec<Option<usize>> = Vec::with_capacity(specs.len());
        for (index, spec) in specs.iter().enumerate() {
            if let Some(&slot) = slot_of.get(&spec.card) {
                slots.push(Some(slot));
                continue;
            }
            let Some(input) = self.book.query_input(spec, t, defaults)? else {
                slots.push(None);
                continue;
            };
            slot_of.insert(spec.card, inputs.len());
            slots.push(Some(inputs.len()));
            spec_of.push(index);
            inputs.push(input);
        }
        Ok(Built {
            specs,
            slots,
            inputs,
            spec_of,
        })
    }

    pub(crate) fn defaults(&self, line: &QueryLine) -> Result<QueryDefaults> {
        Ok(QueryDefaults {
            state: line.state.as_ref().map(Kind::code).transpose()?,
            targets: match (line.targets, line.target) {
                (Some(targets), _) => targets,
                (None, Some(target)) => [Some(target); 4],
                (None, None) => [Some(self.target); 4],
            },
            enforce_grade_order: line.enforce_grade_order.unwrap_or(true),
        })
    }

    fn query(&mut self, line: QueryLine, out: &mut dyn Write) -> Result<()> {
        self.flush()?;
        #[cfg(target_arch = "wasm32")]
        let _arithmetic = anki::FastArithmetic::enter(line.fast == Some(true));
        let defaults = self.defaults(&line)?;
        let t = line.t;
        #[derive(Serialize)]
        struct QueryReply<'a> {
            op: &'static str,
            t: i64,
            cards: &'a [i64],
            p_recall: &'a [Option<f64>],
        }
        // Fast path: bare card IDs or "all" avoid allocating ~240-byte CardSpec structs.
        match line.cards {
            QueryCards::All(ref word) if word == "all" => {
                let mut ids: Vec<i64> = self.book.cards.keys().copied().collect();
                ids.sort_unstable();
                let day = day_offset(t, self.book.day0);
                let mut inputs = Vec::with_capacity(ids.len());
                for &id in &ids {
                    if let Some(input) = self.book.query_input_id(id, t, day, &defaults) {
                        inputs.push(input);
                    }
                }
                let recalls = self.recall(&inputs)?;
                let p_recall: Vec<Option<f64>> = recalls
                    .into_iter()
                    .map(|p| p.is_finite().then_some(f64::from(p)))
                    .collect();
                return write_json_line(
                    out,
                    &QueryReply {
                        op: "query",
                        t,
                        cards: &ids,
                        p_recall: &p_recall,
                    },
                );
            }
            QueryCards::List(ref list) if list.iter().all(|c| matches!(c, QueryCard::Id(_))) => {
                let day = day_offset(t, self.book.day0);
                let mut ids = Vec::with_capacity(list.len());
                let mut slot_of: HashMap<i64, usize> = HashMap::with_capacity(list.len());
                let mut inputs = Vec::with_capacity(list.len());
                let mut slots: Vec<Option<usize>> = Vec::with_capacity(list.len());
                for card in list {
                    let QueryCard::Id(id) = *card else {
                        unreachable!()
                    };
                    ids.push(id);
                    if let Some(&slot) = slot_of.get(&id) {
                        slots.push(Some(slot));
                        continue;
                    }
                    let Some(input) = self.book.query_input_id(id, t, day, &defaults) else {
                        slots.push(None);
                        continue;
                    };
                    slot_of.insert(id, inputs.len());
                    slots.push(Some(inputs.len()));
                    inputs.push(input);
                }
                let recalls = self.recall(&inputs)?;
                let p_recall: Vec<Option<f64>> = slots
                    .into_iter()
                    .map(|slot| slot.and_then(|s| recalls[s].is_finite().then_some(f64::from(recalls[s]))))
                    .collect();
                return write_json_line(
                    out,
                    &QueryReply {
                        op: "query",
                        t,
                        cards: &ids,
                        p_recall: &p_recall,
                    },
                );
            }
            cards => {
                let built = self.build(cards, t, &defaults)?;
                let recalls = self.recall(&built.inputs)?;
                let ids = built.card_ids();
                let p_recall: Vec<Option<f64>> = built
                    .slots
                    .iter()
                    .map(|slot| slot.and_then(|s| recalls[s].is_finite().then_some(f64::from(recalls[s]))))
                    .collect();
                return write_json_line(
                    out,
                    &QueryReply {
                        op: "query",
                        t,
                        cards: &ids,
                        p_recall: &p_recall,
                    },
                );
            }
        }
    }

    /// The fork's `predict_retrievability_many_from_warm_up`, a batch at a
    /// time.
    pub(crate) fn recall(&mut self, inputs: &[ReviewInput]) -> Result<Vec<f32>> {
        let mut recalls: Vec<f32> = Vec::with_capacity(inputs.len());
        for batch in inputs.chunks(QUERY_BATCH) {
            recalls.extend(
                self.runtime
                    .predict_retrievability_many_from_warm_up(batch.to_vec())?,
            );
        }
        self.queries += recalls.len() as u64;
        Ok(recalls)
    }

    /// The engine's own state after the model's was replaced or emptied.
    pub(crate) fn state_replaced(&mut self) {
        self.pending.clear();
        self.pending_ids.clear();
        self.pending_previous.clear();
        self.frames.clear();
        self.store = None;
        self.dirty_cards.clear();
        self.time_history = None;
        self.memorised = None;
    }

    pub(crate) fn reset(&mut self) -> Result<serde_json::Value> {
        self.state_replaced();
        self.runtime.reset_warm_up_state();
        self.runtime.restore_cache_state(&self.initial_cache)?;
        self.book.cards.clear();
        self.reviews = 0;
        self.last_review = 0;
        if let Some(times) = self.times.as_mut() {
            times.clear();
        }
        self.times_complete = true;
        crate::collect_memory();
        Ok(json!({"op": "reset"}))
    }

    fn hello(&self) -> serde_json::Value {
        json!({
            "op": "hello",
            "protocol": PROTOCOL,
            "version": env!("CARGO_PKG_VERSION"),
            "operations": operations(),
            "capabilities": CAPABILITIES,
            "model": self.about,
            "curve": self.runtime.has_curve(),
            "paired": self.runtime.is_paired(),
            "answer_times": self.runtime.has_answer_time_head(),
            "undo_frames": self.max_frames,
        })
    }

    /// A line for the caller about a request that takes long; at most ten a
    /// second. Fails when the caller has sent `cancel`.
    pub(crate) fn progress<'a>(
        cancel: &'a AtomicUsize,
        out: &'a mut dyn Write,
        of: &'a str,
    ) -> impl FnMut(u32, u32) -> std::io::Result<()> + 'a {
        let mut last = Instant::now();
        let mut first = true;
        move |current, total| {
            if crate::cancel_requested(cancel) {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::Interrupted,
                    "cancelled",
                ));
            }
            if first || current >= total || last.elapsed().as_millis() >= 100 {
                first = false;
                last = Instant::now();
                writeln!(
                    out,
                    "{}",
                    json!({"op": "progress", "of": of, "current": current, "total": total})
                )?;
                out.flush()?;
            }
            Ok(())
        }
    }

    pub(crate) fn handle(
        &mut self,
        line: &str,
        out: &mut dyn Write,
        started: Instant,
    ) -> Result<Option<serde_json::Value>> {
        // Fast single-pass op peek when "op" is the first key (avoids scanning
        // huge JSON arrays twice); falls back to full Op parse otherwise.
        let op: std::borrow::Cow<'_, str> = match extract_op_fast(line) {
            Some(name) => std::borrow::Cow::Borrowed(name),
            None => serde_json::from_str::<Op>(line)?.op,
        };
        fn read<'a, T: Deserialize<'a>>(line: &'a str) -> Result<T> {
            Ok(serde_json::from_str(line)?)
        }
        if UNAVAILABLE.contains(&op.as_ref()) {
            bail!("{op} is not available in the WebAssembly engine");
        }
        match op.as_ref() {
            "review" => self.review(read(line)?).map(|_| None),
            "query" => self.query(read(line)?, out).map(|_| None),
            "save" => self.save(&read::<PathLine>(line)?.path).map(Some),
            "load" => self.load(&read::<PathLine>(line)?.path).map(Some),
            "reset" => {
                let _: serde::de::IgnoredAny = read(line)?;
                self.reset().map(Some)
            }
            "hello" => {
                let _: serde::de::IgnoredAny = read(line)?;
                Ok(Some(self.hello()))
            }
            "stats" => {
                let _: serde::de::IgnoredAny = read(line)?;
                self.flush().map(|_| {
                    let mut stats = json!({
                        "op": "stats",
                        "reviews": self.reviews,
                        "queries": self.queries,
                        "cards": self.book.cards.len(),
                        "seconds": started.elapsed().as_secs_f64(),
                        "frames": self.frames.len(),
                        "last_review": self.last_review,
                        "times_complete": self.times.is_some() && self.times_complete,
                    });
                    if let Some(memory) = resident_memory() {
                        stats["memory"] = json!(memory);
                    }
                    // (how often the module's memory was made larger: engine/wasm/src/lib.rs)
                    #[cfg(target_arch = "wasm32")]
                    {
                        stats["memory_grows"] = json!(crate::memory_grows());
                    }
                    Some(stats)
                })
            }
            "cancel" => {
                let _: serde::de::IgnoredAny = read(line)?;
                Ok(None)
            }
            "predict" => self.predict(read(line)?, out).map(|_| None),
            "after" => self.after(read(line)?).map(Some),
            "answer_times" => self.answer_times(read(line)?).map(Some),
            "answer_time_features" => self
                .answer_time_features(read::<CardsLine>(line)?.cards)
                .map(Some),
            "answer_history" => self
                .answer_history(read::<AnswerHistoryLine>(line)?.history)
                .map(Some),
            "answer" => self.answer(read(line)?).map(Some),
            "undo" => {
                let line: UndoLine = read(line)?;
                self.undo(line.ids, line.count).map(Some)
            }
            "checkpoint" => {
                let line: CheckpointLine = read(line)?;
                self.checkpoint(&line.path, line.full, line.durable.unwrap_or(true))
                    .map(Some)
            }
            "restore" => self.restore(&read::<PathLine>(line)?.path).map(Some),
            "memorised_begin" => {
                let line: MemorisedBeginLine = read(line)?;
                self.memorised_begin(line.path, line.skip_through).map(Some)
            }
            "memorised_end" => {
                let line: MemorisedEndLine = read(line)?;
                self.memorised_end(line.last_day, line.stop, out).map(Some)
            }
            "history_predictions" => self
                .history_predictions(read::<HistoryPredictionsLine>(line)?.reviews, out)
                .map(Some),
            "simulate_workload" => self.simulate_workload(read(line)?, out).map(Some),
            "compare_workloads" => self.compare_workloads(read(line)?, out).map(Some),
            "forecast_workload" => self.forecast_workload(read(line)?, out).map(Some),
            "forecast_instant_workload" => {
                self.forecast_instant_workload(read(line)?, out).map(Some)
            }
            other => bail!("unknown op {other:?}; one of {:?}", operations()),
        }
    }
}

/// Streams a `Serialize` reply directly to `out` without allocating a
/// `serde_json::Value` DOM tree.
pub(crate) fn write_json_line<T: Serialize>(out: &mut dyn Write, value: &T) -> Result<()> {
    serde_json::to_writer(&mut *out, value)?;
    out.write_all(b"\n")?;
    out.flush()?;
    Ok(())
}

/// Extracts `"op"` without parsing the whole JSON object when it appears as
/// the first key with an unescaped ASCII string value.
fn extract_op_fast(line: &str) -> Option<&str> {
    let bytes = line.as_bytes();
    let mut i = 0;
    while i < bytes.len() && bytes[i].is_ascii_whitespace() {
        i += 1;
    }
    if bytes.get(i) != Some(&b'{') {
        return None;
    }
    i += 1;
    while i < bytes.len() && bytes[i].is_ascii_whitespace() {
        i += 1;
    }
    if !bytes[i..].starts_with(b"\"op\"") {
        return None;
    }
    i += 4;
    while i < bytes.len() && bytes[i].is_ascii_whitespace() {
        i += 1;
    }
    if bytes.get(i) != Some(&b':') {
        return None;
    }
    i += 1;
    while i < bytes.len() && bytes[i].is_ascii_whitespace() {
        i += 1;
    }
    if bytes.get(i) != Some(&b'"') {
        return None;
    }
    i += 1;
    let start = i;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'"' {
            return std::str::from_utf8(&bytes[start..i]).ok();
        }
        if b == b'\\' || b < 0x20 {
            return None;
        }
        i += 1;
    }
    None
}

/// The memory the WebAssembly engine holds, in bytes. It only ever grows: what
/// the engine gives back stays the module's, for it to use again.
#[cfg(target_arch = "wasm32")]
fn resident_memory() -> Option<u64> {
    Some(core::arch::wasm32::memory_size::<0>() as u64 * 65_536)
}

/// The memory the process holds now, in bytes; known on Linux only.
#[cfg(not(target_arch = "wasm32"))]
fn resident_memory() -> Option<u64> {
    if let Ok(status) = std::fs::read_to_string("/proc/self/status") {
        for line in status.lines() {
            if let Some(rest) = line.strip_prefix("VmRSS:") {
                if let Some(kb) = rest.split_whitespace().next().and_then(|s| s.parse::<u64>().ok()) {
                    return Some(kb * 1024);
                }
            }
        }
    }
    let statm = std::fs::read_to_string("/proc/self/statm").ok()?;
    let pages: u64 = statm.split_whitespace().nth(1)?.parse().ok()?;
    Some(pages * 4096)
}

struct TempDir(PathBuf);

impl Drop for TempDir {
    fn drop(&mut self) {
        // (the WebAssembly engine never makes one: `beside_its_head`)
        #[cfg(not(target_arch = "wasm32"))]
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn model_kind(name: Option<&str>, path: &Path, option: &str) -> Result<(String, ModelKind)> {
    // models/sm92.bin: the kind is the file's name unless given
    let name = match name {
        Some(kind) => kind.to_string(),
        None => path
            .file_stem()
            .map(|stem| stem.to_string_lossy().into_owned())
            .unwrap_or_default(),
    };
    let kind =
        ModelKind::parse(&name).with_context(|| format!("model kind {name:?} (give {option})"))?;
    Ok((name, kind))
}

/// Links `src` to `dst` without copying bytes when possible, falling back to a copy.
fn link_or_copy(src: &Path, dst: &Path) -> std::io::Result<()> {
    if std::fs::hard_link(src, dst).is_ok() {
        return Ok(());
    }
    #[cfg(unix)]
    if let Ok(abs) = std::fs::canonicalize(src) {
        if std::os::unix::fs::symlink(abs, dst).is_ok() {
            return Ok(());
        }
    }
    std::fs::copy(src, dst).map(|_| ())
}

/// The fork looks for a model's answer-time head beside its weights, as
/// `time_head.f32.bin`. Where the weights lie with other models' in one
/// folder, weights and head are given to it in a folder of their own.
#[cfg(not(target_arch = "wasm32"))]
fn beside_its_head(weights: &Path, head: &Path, tag: &str) -> Result<(TempDir, PathBuf)> {
    let unique = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|since| since.as_nanos())
        .unwrap_or_default();
    let folder =
        std::env::temp_dir().join(format!("rwkv-sim-{}-{tag}-{unique}", std::process::id()));
    std::fs::create_dir(&folder).with_context(|| format!("{}", folder.display()))?;
    let guard = TempDir(folder);
    let staged = guard.0.join("weights.f32.bin");
    link_or_copy(weights, &staged).with_context(|| format!("{}", weights.display()))?;
    link_or_copy(head, &guard.0.join("time_head.f32.bin"))
        .with_context(|| format!("--{tag}-time-head {}", head.display()))?;
    Ok((guard, staged))
}

/// The WebAssembly engine has no folder for temporary files: its host puts
/// the head beside the weights itself.
#[cfg(target_arch = "wasm32")]
fn beside_its_head(_weights: &Path, _head: &Path, tag: &str) -> Result<(TempDir, PathBuf)> {
    bail!("--{tag}-time-head is not available in the WebAssembly engine: put the head beside the weights, as time_head.f32.bin")
}

impl Sim {
    #[cfg_attr(not(target_arch = "wasm32"), allow(dead_code))]
    pub(crate) fn finish(&mut self) -> Result<()> {
        self.flush()?;
        if let Some(out) = self.predictions.as_mut() {
            out.flush()?;
        }
        Ok(())
    }
}

pub(crate) fn open(args: &Args) -> Result<Sim> {
    let model_path = PathBuf::from(args.get("model").context("--model is needed")?);
    let (kind_name, kind) = model_kind(args.get("kind"), &model_path, "--kind")?;
    let precision_name = args.get("precision").unwrap_or("int8");
    let precision = StatePrecision::parse(precision_name)
        .context("--precision: f32, int8, compact_lowrank, compact_cards_int4, compact_cards_int8, compact_lowrank_int8, compact_lowrank_int6, or cards_int4_notes_int8")?;
    let model_len = std::fs::metadata(&model_path)
        .with_context(|| format!("model file {}", model_path.display()))?
        .len();
    let meta: Meta = match args.get("meta") {
        Some(path) => serde_json::from_slice(&std::fs::read(path).context("--meta")?)
            .context("meta.json")?,
        None => Meta {
            default_preset: 1,
            ..Default::default()
        },
    };
    let day0 = match args.get("day0") {
        Some(day0) => day0.parse().context("--day0")?,
        None => meta.day0,
    };
    let target = match args.get("target") {
        Some(target) => target.parse().context("--target")?,
        None => MODEL_TARGET_RETENTION,
    };
    let max_frames = match args.get("undo-frames") {
        Some(frames) => frames.parse().context("--undo-frames")?,
        None => 128,
    };
    let mut model_key = format!("{kind_name}/{precision_name}/{model_len}");
    let mut about = json!({"kind": kind_name, "precision": precision_name});
    let staged = match args.get("time-head") {
        Some(head) => Some(beside_its_head(&model_path, Path::new(head), "main")?),
        None => None,
    };
    let weights = match &staged {
        Some((_, weights)) => weights.clone(),
        None => model_path.clone(),
    };
    let mut staged_instant = None;
    let loaded = match args.get("instant-model") {
        Some(instant_path) => {
            let instant_path = PathBuf::from(instant_path);
            let (instant_name, instant_kind) =
                model_kind(args.get("instant-kind"), &instant_path, "--instant-kind")?;
            let instant_len = std::fs::metadata(&instant_path)
                .with_context(|| format!("model file {}", instant_path.display()))?
                .len();
            model_key.push_str(&format!("+{instant_name}/{instant_len}"));
            about["instant"] = json!(instant_name);
            let instant_weights = match args.get("instant-time-head") {
                Some(head) => {
                    let s = beside_its_head(&instant_path, Path::new(head), "instant")?;
                    let w = s.1.clone();
                    staged_instant = Some(s);
                    w
                }
                None => instant_path,
            };
            RwkvRuntime::load_paired(
                weights,
                instant_weights,
                MODEL_TARGET_RETENTION,
                MODEL_MAX_INTERVAL_DAYS,
                precision,
                kind,
                instant_kind,
            )
        }
        None => RwkvRuntime::load_with_precision(
            weights,
            MODEL_TARGET_RETENTION,
            MODEL_MAX_INTERVAL_DAYS,
            precision,
            kind,
        ),
    };
    drop(staged);
    drop(staged_instant);
    let runtime = loaded.context("loading the model")?;
    let predictions = match args.get("predictions") {
        Some(path) => {
            let mut out = BufWriter::new(File::create(path).context("--predictions")?);
            writeln!(out, "revlog_id,card_id,p_recall")?;
            Some(out)
        }
        None => None,
    };
    let cancel = Arc::new(AtomicUsize::new(0));
    let track_times = runtime.has_answer_time_head();
    Ok(Sim {
        initial_cache: runtime.cache_state(),
        runtime,
        model_key,
        about,
        book: Book {
            day0,
            deck_presets: meta.deck_presets,
            default_preset: meta.default_preset,
            cards: HashMap::new(),
        },
        target,
        pending: Vec::new(),
        pending_ids: Vec::new(),
        pending_previous: Vec::new(),
        reviews: 0,
        queries: 0,
        last_review: 0,
        predictions,
        frames: VecDeque::new(),
        max_frames,
        times: track_times.then(Vec::new),
        times_complete: true,
        time_history: None,
        store: None,
        dirty_cards: HashSet::new(),
        memorised: None,
        cancel,
    })
}

#[cfg(not(target_arch = "wasm32"))]
pub(crate) fn main(args: Args) -> Result<()> {
    let mut sim = open(&args)?;
    let cancel = sim.cancel.clone();
    let stdout = std::io::stdout();
    let mut out = BufWriter::with_capacity(64 * 1024, stdout.lock());
    let started = Instant::now();
    if let Some(path) = args.get("load") {
        let done = sim.load(Path::new(path))?;
        write_json_line(&mut out, &done)?;
    }
    // Lines are read by a thread of their own, so that `cancel` is seen while
    // a request is being worked on. What it has read waits in a queue of
    // limited length: a caller that writes faster than the engine works is
    // held back by the pipe, as before.
    enum Read {
        Line(std::io::Result<String>),
        /// A `cancel` was read here.
        Cancel,
    }
    let (sender, lines) = sync_channel::<Read>(1024);
    let input_path = args.get("input").map(str::to_string);
    let reader_cancel = cancel.clone();
    std::thread::Builder::new()
        .name("rwkv-sim-input".into())
        .spawn(move || {
            let input: Box<dyn BufRead> = match &input_path {
                Some(path) => match File::open(path) {
                    Ok(file) => Box::new(BufReader::with_capacity(1 << 20, file)),
                    Err(err) => {
                        let _ = sender.send(Read::Line(Err(std::io::Error::new(
                            err.kind(),
                            format!("--input {path}: {err}"),
                        ))));
                        return;
                    }
                },
                None => Box::new(BufReader::with_capacity(1 << 20, std::io::stdin().lock())),
            };
            for line in input.lines() {
                let item = match line {
                    Ok(line) if is_cancel(&line) => {
                        reader_cancel.fetch_add(1, Ordering::Release);
                        Read::Cancel
                    }
                    line => Read::Line(line),
                };
                if sender.send(item).is_err() {
                    break;
                }
            }
        })
        .context("starting the input thread")?;
    let mut number = 0;
    for item in lines {
        number += 1;
        let line = match item {
            Read::Line(line) => line?,
            Read::Cancel => {
                // whatever it was meant for has ended by now
                cancel.fetch_sub(1, Ordering::AcqRel);
                continue;
            }
        };
        if line.trim().is_empty() {
            continue;
        }
        let result = sim.handle(&line, &mut out, started);
        match result {
            Ok(None) => {}
            Ok(Some(reply)) => {
                write_json_line(&mut out, &reply)?;
            }
            Err(err) => {
                writeln!(
                    out,
                    "{}",
                    json!({"error": format!("{err:#}"), "line": number})
                )?;
                out.flush()?;
            }
        }
    }
    sim.flush()?;
    if let Some(out) = sim.predictions.as_mut() {
        out.flush()?;
    }
    sim.runtime.finish_warm_up_state_checkpoints()?;
    eprintln!(
        "rwkv-sim: {} reviews, {} predictions, {} cards, {:.1} s",
        sim.reviews,
        sim.queries,
        sim.book.cards.len(),
        started.elapsed().as_secs_f64()
    );
    Ok(())
}

/// `{"op":"cancel"}`: stops the request being worked on, if it is one that
/// can be stopped.
fn is_cancel(line: &str) -> bool {
    if let Some(op) = extract_op_fast(line) {
        return op == "cancel";
    }
    line.len() < 256
        && line.contains("\"op\"")
        && serde_json::from_str::<Op>(line).is_ok_and(|line| line.op == "cancel")
}
