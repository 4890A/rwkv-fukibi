// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The fork's workload functions on the state the engine holds, which they
//! leave as it is: the desired-retention simulation, the comparison with
//! FSRS and the forecasts. A request carries what the fork's bridge
//! (`pylib/rsbridge/lib.rs`) takes for the function of the same name; the
//! reply is what it returns.

use std::cell::RefCell;
use std::io::Write;
use std::time::Instant;

use anki::deckconfig::ReviewCardOrder;
use anki::rwkv::decode_instant_forecast_decks;
use anki::rwkv::ReviewInput;
use anki::rwkv::RwkvComparisonBackgroundReview;
use anki::rwkv::RwkvComparisonCard;
use anki::rwkv::RwkvComparisonConfig;
use anki::rwkv::RwkvComparisonLearner;
use anki::rwkv::RwkvForecastBand;
use anki::rwkv::RwkvForecastCard;
use anki::rwkv::RwkvForecastGroup;
use anki::rwkv::RwkvForecastScheduler;
use anki::rwkv::RwkvInstantForecastCard;
use anki::rwkv::RwkvInstantForecastConfig;
use anki::rwkv::RwkvInstantReviewTimeGrade;
use anki::rwkv::RwkvInstantReviewTimeModel;
use anki::rwkv::RwkvPerformanceScenario;
use anki::rwkv::RwkvWorkloadForecastConfig;
use anki::rwkv::RwkvWorkloadForecastOutput;
use anki::rwkv::RwkvWorkloadReviewModel;
use anki::rwkv::RwkvWorkloadSimulationConfig;
use anki::rwkv::RwkvWorkloadSimulationInput;
use anki::rwkv::RwkvWorkloadSimulationOutput;
use anyhow::anyhow;
use anyhow::bail;
use anyhow::Context;
use anyhow::Result;
use serde::Deserialize;
use serde_json::json;

use crate::run::Built;
use crate::run::Kind;
use crate::run::QueryCards;
use crate::run::QueryDefaults;
use crate::run::Sim;

fn one() -> u32 {
    1
}

fn one_f32() -> f32 {
    1.0
}

/// The cards a workload request is about, as `query` takes them.
#[derive(Deserialize)]
pub(crate) struct Cards {
    cards: QueryCards,
    t: i64,
    state: Option<Kind>,
    target: Option<f32>,
    targets: Option<[Option<f32>; 4]>,
    enforce_grade_order: Option<bool>,
}

/// The fork's `RwkvWorkloadReviewModel`: seconds an answer of each grade
/// takes, and the share of each grade by a bucket of predicted recall.
#[derive(Deserialize)]
struct ReviewModel {
    grade_seconds: [f32; 4],
    #[serde(default)]
    bucket_probabilities: Vec<(u32, f32, f32, f32, f32)>,
}

impl ReviewModel {
    fn into_fork(self) -> RwkvWorkloadReviewModel {
        RwkvWorkloadReviewModel {
            grade_seconds: self.grade_seconds,
            bucket_probabilities: self
                .bucket_probabilities
                .into_iter()
                .map(|(bucket, again, hard, good, easy)| (bucket, [again, hard, good, easy]))
                .collect(),
        }
    }
}

#[derive(Deserialize)]
pub(crate) struct SimulateLine {
    #[serde(flatten)]
    cards: Cards,
    min_dr: u32,
    max_dr: u32,
    #[serde(default = "one")]
    step: u32,
    days: u32,
    review_limit: u32,
    new_limit: u32,
    #[serde(default)]
    new_cards_ignore_review_limit: bool,
    max_interval: u32,
    #[serde(default)]
    review_order: i32,
    suspend_after_lapses: Option<u32>,
    #[serde(default = "one")]
    state_update_interval: u32,
    #[serde(flatten)]
    model: ReviewModel,
}

/// A recorded answer of the comparison's background (the fork's
/// `RwkvComparisonBackgroundReview`).
#[derive(Deserialize)]
struct Background {
    card: i64,
    note: Option<i64>,
    deck: Option<i64>,
    preset: Option<i64>,
    rating: u8,
    ms: Option<i64>,
    kind: Option<Kind>,
    day_offset: Option<i64>,
    elapsed_days: Option<i64>,
    elapsed_seconds: Option<i64>,
    pattern_day: u32,
    second_of_day: u32,
    last_review_day: i64,
    last_review_second: i64,
}

#[derive(Deserialize)]
pub(crate) struct CompareLine {
    #[serde(flatten)]
    cards: Cards,
    min_dr: u32,
    max_dr: u32,
    #[serde(default = "one")]
    step: u32,
    days: u32,
    review_limit: f32,
    new_limit: f32,
    #[serde(default)]
    new_cards_ignore_review_limit: bool,
    max_interval: u32,
    #[serde(default)]
    review_order: i32,
    suspend_after_lapses: Option<u32>,
    learner: String,
    #[serde(default)]
    scenario: Option<String>,
    #[serde(default = "one")]
    repetitions: u32,
    #[serde(default = "one_f32")]
    output_scale: f32,
    #[serde(default)]
    background: Vec<Background>,
    #[serde(flatten)]
    model: ReviewModel,
}

#[derive(Deserialize)]
struct Group {
    group: i64,
    review_limit: u32,
    new_limit: u32,
    #[serde(default)]
    reviews_done_today: u32,
    #[serde(default)]
    new_done_today: u32,
}

#[derive(Deserialize)]
pub(crate) struct ForecastLine {
    #[serde(flatten)]
    cards: Cards,
    days: u32,
    #[serde(default = "one")]
    paths: u32,
    #[serde(default)]
    seed: u32,
    #[serde(default)]
    groups: Vec<Group>,
    default_review_limit: u32,
    default_new_limit: u32,
    #[serde(default)]
    new_cards_ignore_review_limit: bool,
    max_interval: u32,
    #[serde(default)]
    review_order: i32,
    suspend_after_lapses: Option<u32>,
    #[serde(default = "one")]
    state_update_interval: u32,
    #[serde(default)]
    single_step_answers: bool,
    #[serde(flatten)]
    model: ReviewModel,
}

#[derive(Deserialize)]
pub(crate) struct InstantForecastLine {
    #[serde(flatten)]
    cards: Cards,
    /// The decks and their presets as Anki's messages (`anki.decks.Deck`,
    /// `anki.deck_config.DeckConfig`), each in hexadecimal.
    decks: Vec<String>,
    deck_configs: Vec<String>,
    study_deck_id: i64,
    #[serde(default)]
    timing_patterns: Vec<Vec<(u32, u32)>>,
    #[serde(default)]
    timing_pattern_success_shares: Vec<(f32, f32, f32)>,
    days: u32,
    #[serde(default = "one")]
    paths: u32,
    #[serde(default)]
    seed: u32,
    today: u32,
    #[serde(default)]
    new_cards_ignore_review_limit: bool,
    #[serde(default)]
    fsrs_learning_queues_disabled: bool,
    #[serde(default)]
    fsrs_short_term_with_steps_enabled: bool,
    #[serde(default)]
    learn_ahead_secs: u32,
    #[serde(default)]
    now_millis: u32,
    #[serde(default)]
    same_day_allowed: bool,
    #[serde(default)]
    min_intervening_reviews: u32,
    #[serde(default)]
    min_elapsed_secs: u32,
    #[serde(default = "one")]
    refresh_interval: u32,
    #[serde(default)]
    candidate_refresh_enabled: bool,
    #[serde(default)]
    candidate_refresh_limit: usize,
    #[serde(default)]
    precompute_next_card: bool,
    #[serde(default)]
    review_order: i32,
    scenario_sigma: Option<f32>,
    /// A progress line for every simulated day, with its five numbers.
    #[serde(default)]
    report_days: bool,
    #[serde(default)]
    stratified_answers: bool,
    #[serde(default = "one_f32")]
    stratified_scale: f32,
    #[serde(default)]
    stratified_bias_sd: f32,
    #[serde(default)]
    stratified_review_variance: f32,
    /// Reference seconds, and for each grade intercept, slope, lowest and
    /// highest recall, and the seconds to fall back on.
    review_time_model: Option<(f32, Vec<Option<(f32, f32, f32, f32, f32)>>)>,
    #[serde(flatten)]
    model: ReviewModel,
}

fn review_order(order: i32) -> ReviewCardOrder {
    // as the fork's bridge
    order.try_into().unwrap_or(ReviewCardOrder::Day)
}

fn unhex(text: &str) -> Result<Vec<u8>> {
    let digits = text.as_bytes();
    if digits.len() % 2 != 0 {
        bail!("an odd number of hexadecimal digits");
    }
    digits
        .chunks(2)
        .map(|pair| {
            std::str::from_utf8(pair)
                .ok()
                .and_then(|pair| u8::from_str_radix(pair, 16).ok())
                .ok_or_else(|| anyhow!("not hexadecimal"))
        })
        .collect()
}

fn output(output: RwkvWorkloadSimulationOutput) -> serde_json::Value {
    let points: Vec<(u32, f32, f32, f32, u32)> = output
        .points
        .into_iter()
        .map(|(dr, point)| {
            (
                dr,
                point.memorized,
                point.weighted_memorized,
                point.cost,
                point.review_count,
            )
        })
        .collect();
    json!({
        "reviewless_end_memorized": output.reviewless_end_memorized,
        "reviewless_end_weighted_memorized": output.reviewless_end_weighted_memorized,
        "points": points,
    })
}

fn band(band: RwkvForecastBand) -> [f32; 6] {
    [band.mean, band.p1, band.p5, band.p50, band.p95, band.p99]
}

fn forecast_output(op: &str, output: RwkvWorkloadForecastOutput) -> serde_json::Value {
    let days: Vec<serde_json::Value> = output
        .days
        .into_iter()
        .map(|day| {
            json!({
                "day": day.day,
                "due": band(day.due),
                "done": band(day.done),
                "new": band(day.new),
                "lapses": band(day.lapses),
                "seconds": band(day.seconds),
            })
        })
        .collect();
    let groups: Vec<serde_json::Value> = output
        .groups
        .into_iter()
        .map(|group| {
            json!({
                "group": group.group,
                "due_mean": group.due_mean,
                "done_mean": group.done_mean,
                "new_mean": group.new_mean,
            })
        })
        .collect();
    json!({
        "op": op,
        "paths": output.paths,
        "days": days,
        "groups": groups,
        "estimated_fsrs_states": output.estimated_fsrs_states,
        "scenarios": output.scenarios,
    })
}

impl Sim {
    /// The cards of a workload request as the fork's simulation inputs: a
    /// question about each card now, and the card's interval, ease, answers
    /// and lapses.
    fn workload_cards(&mut self, cards: Cards) -> Result<(Built, Vec<RwkvWorkloadSimulationInput>)> {
        self.flush()?;
        let defaults = QueryDefaults {
            state: cards.state.as_ref().map(Kind::code).transpose()?,
            targets: match (cards.targets, cards.target) {
                (Some(targets), _) => targets,
                (None, Some(target)) => [Some(target); 4],
                (None, None) => [Some(self.target); 4],
            },
            enforce_grade_order: cards.enforce_grade_order.unwrap_or(true),
        };
        let mut built = self.build(cards.cards, cards.t, &defaults)?;
        if let Some(missing) = built.slots.iter().position(Option::is_none) {
            bail!(
                "card {} has no review: it needs \"note\" and \"deck\"",
                built.specs[missing].card
            );
        }
        let inputs = std::mem::take(&mut built.inputs)
            .into_iter()
            .zip(&built.spec_of)
            .map(|(review_input, &spec)| {
                let spec = &built.specs[spec];
                RwkvWorkloadSimulationInput {
                    review_input,
                    interval_days: spec.ivl,
                    ease_factor: spec.factor,
                    reps: spec.reps,
                    lapses: spec.lapses,
                }
            })
            .collect();
        Ok((built, inputs))
    }

    /// `RwkvRuntime::simulate_workload_from_warm_up`.
    pub(crate) fn simulate_workload(
        &mut self,
        line: SimulateLine,
        out: &mut dyn Write,
    ) -> Result<serde_json::Value> {
        let (_, inputs) = self.workload_cards(line.cards)?;
        let config = RwkvWorkloadSimulationConfig {
            min_dr: line.min_dr,
            max_dr: line.max_dr,
            target_dr_step: line.step,
            days_to_simulate: line.days,
            review_limit: line.review_limit,
            new_limit: line.new_limit,
            new_cards_ignore_review_limit: line.new_cards_ignore_review_limit,
            max_interval: line.max_interval,
            review_order: review_order(line.review_order),
            suspend_after_lapses: line.suspend_after_lapses,
            state_update_interval: line.state_update_interval,
            review_model: line.model.into_fork(),
        };
        let cancel = self.cancel.clone();
        let mut progress = Sim::progress(&cancel, out, "simulate_workload");
        let mut reply = output(self.runtime.simulate_workload_from_warm_up(
            inputs,
            config,
            &mut progress,
        )?);
        crate::collect_memory();
        reply["op"] = json!("simulate_workload");
        Ok(reply)
    }

    /// `RwkvRuntime::compare_workloads_from_warm_up`.
    pub(crate) fn compare_workloads(
        &mut self,
        line: CompareLine,
        out: &mut dyn Write,
    ) -> Result<serde_json::Value> {
        let (mut built, inputs) = self.workload_cards(line.cards)?;
        let mut cards = Vec::with_capacity(inputs.len());
        for (input, &spec) in inputs.into_iter().zip(&built.spec_of) {
            let spec = &mut built.specs[spec];
            cards.push(RwkvComparisonCard {
                due_day: spec
                    .due_day
                    .flatten()
                    .with_context(|| format!("card {} needs \"due_day\"", spec.card))?,
                fsrs_memory: spec.fsrs_memory,
                fsrs_parameters: std::mem::take(&mut spec.fsrs_parameters),
                historical_retention: spec.historical_retention.unwrap_or(0.9),
                input,
            });
        }
        let learner = match line.learner.as_str() {
            "fsrs" => RwkvComparisonLearner::Fsrs,
            "rwkv" => RwkvComparisonLearner::Rwkv,
            other => bail!("\"learner\" is fsrs or rwkv, not {other:?}"),
        };
        let scenario = match line.scenario.as_deref().unwrap_or("steady") {
            "steady" => RwkvPerformanceScenario::Steady,
            "temporary_drop" => RwkvPerformanceScenario::TemporaryDrop,
            "persistent_drop" => RwkvPerformanceScenario::PersistentDrop,
            "temporary_improvement" => RwkvPerformanceScenario::TemporaryImprovement,
            other => bail!(
                "\"scenario\" is steady, temporary_drop, persistent_drop or temporary_improvement, not {other:?}"
            ),
        };
        let mut background = Vec::with_capacity(line.background.len());
        for review in line.background {
            let known = self.book.cards.get(&review.card).copied();
            background.push(RwkvComparisonBackgroundReview {
                input: ReviewInput {
                    card_id: review.card,
                    note_id: review.note.or(known.map(|card| card.note)),
                    deck_id: review.deck.or(known.map(|card| card.deck)),
                    preset_id: review.preset.or(known.map(|card| card.preset)),
                    is_query: false,
                    ease: Some(review.rating),
                    duration_millis: review.ms,
                    card_type: review.kind.as_ref().map(Kind::code).transpose()?,
                    day_offset: review.day_offset,
                    current_elapsed_days: review.elapsed_days,
                    current_elapsed_seconds: review.elapsed_seconds,
                    target_retentions: [None; 4],
                    enforce_grade_order: true,
                    show_millis: None,
                },
                pattern_day: review.pattern_day,
                second_of_day: review.second_of_day,
                last_review_day: review.last_review_day,
                last_review_second: review.last_review_second,
            });
        }
        let config = RwkvComparisonConfig {
            min_dr: line.min_dr,
            max_dr: line.max_dr,
            target_dr_step: line.step,
            days_to_simulate: line.days,
            review_limit: line.review_limit,
            new_limit: line.new_limit,
            new_cards_ignore_review_limit: line.new_cards_ignore_review_limit,
            max_interval: line.max_interval,
            review_order: review_order(line.review_order),
            suspend_after_lapses: line.suspend_after_lapses,
            learner,
            scenario,
            repetitions: line.repetitions,
            output_scale: line.output_scale,
            review_model: line.model.into_fork(),
            background,
        };
        let cancel = self.cancel.clone();
        let mut progress = Sim::progress(&cancel, out, "compare_workloads");
        let compared = self
            .runtime
            .compare_workloads_from_warm_up(cards, config, &mut progress)?;
        crate::collect_memory();
        Ok(json!({
            "op": "compare_workloads",
            "fsrs_scored_by_fsrs": output(compared.fsrs_scored_by_fsrs),
            "rwkv_scored_by_fsrs": output(compared.rwkv_scored_by_fsrs),
            "fsrs_scored_by_rwkv": output(compared.fsrs_scored_by_rwkv),
            "rwkv_scored_by_rwkv": output(compared.rwkv_scored_by_rwkv),
            "estimated_fsrs_states": compared.estimated_fsrs_states,
        }))
    }

    /// `RwkvRuntime::forecast_workload_from_warm_up`.
    pub(crate) fn forecast_workload(
        &mut self,
        line: ForecastLine,
        out: &mut dyn Write,
    ) -> Result<serde_json::Value> {
        let (mut built, inputs) = self.workload_cards(line.cards)?;
        let mut cards = Vec::with_capacity(inputs.len());
        for (input, &spec) in inputs.into_iter().zip(&built.spec_of) {
            let spec = &mut built.specs[spec];
            let scheduler = match spec.scheduler.as_deref().unwrap_or("rwkv") {
                "rwkv" => RwkvForecastScheduler::Rwkv,
                "fsrs" => RwkvForecastScheduler::Fsrs,
                "sm2" => RwkvForecastScheduler::Sm2,
                other => bail!("\"scheduler\" is rwkv, fsrs or sm2, not {other:?}"),
            };
            cards.push(RwkvForecastCard {
                due_day: spec.due_day.flatten(),
                group: spec
                    .group
                    .or(input.review_input.deck_id)
                    .unwrap_or_default(),
                desired_retention: spec
                    .desired_retention
                    .or(input.review_input.target_retentions[2])
                    .unwrap_or(self.target),
                scheduler,
                fsrs_memory: spec.fsrs_memory,
                fsrs_parameters: std::mem::take(&mut spec.fsrs_parameters),
                historical_retention: spec.historical_retention.unwrap_or(0.9),
                input,
            });
        }
        let config = RwkvWorkloadForecastConfig {
            days: line.days,
            paths: line.paths,
            seed: line.seed,
            groups: line
                .groups
                .into_iter()
                .map(|group| RwkvForecastGroup {
                    group: group.group,
                    review_limit: group.review_limit,
                    new_limit: group.new_limit,
                    reviews_done_today: group.reviews_done_today,
                    new_done_today: group.new_done_today,
                })
                .collect(),
            default_review_limit: line.default_review_limit,
            default_new_limit: line.default_new_limit,
            new_cards_ignore_review_limit: line.new_cards_ignore_review_limit,
            max_interval: line.max_interval,
            review_order: review_order(line.review_order),
            suspend_after_lapses: line.suspend_after_lapses,
            state_update_interval: line.state_update_interval,
            single_step_answers: line.single_step_answers,
            review_model: line.model.into_fork(),
        };
        let cancel = self.cancel.clone();
        let mut progress = Sim::progress(&cancel, out, "forecast_workload");
        let forecast = self
            .runtime
            .forecast_workload_from_warm_up(cards, config, &mut progress)?;
        crate::collect_memory();
        Ok(forecast_output("forecast_workload", forecast))
    }

    /// `RwkvRuntime::forecast_instant_workload_from_warm_up`.
    pub(crate) fn forecast_instant_workload(
        &mut self,
        line: InstantForecastLine,
        out: &mut dyn Write,
    ) -> Result<serde_json::Value> {
        let (mut built, inputs) = self.workload_cards(line.cards)?;
        let mut cards = Vec::with_capacity(inputs.len());
        for (input, &spec) in inputs.into_iter().zip(&built.spec_of) {
            let spec = &mut built.specs[spec];
            cards.push(RwkvInstantForecastCard {
                due_day: spec.due_day.flatten().unwrap_or_default(),
                group: spec
                    .group
                    .or(input.review_input.deck_id)
                    .unwrap_or_default(),
                desired_retention: spec
                    .desired_retention
                    .or(input.review_input.target_retentions[2])
                    .unwrap_or(self.target),
                instant_enabled: spec.instant_enabled.unwrap_or(true),
                intervening_reviews: spec.intervening_reviews,
                last_kind_and_grade: spec.last_kind_and_grade,
                queue: spec.queue.unwrap_or(2),
                learning_due_millis: spec.learning_due_millis.unwrap_or_default(),
                remaining_steps: spec.remaining_steps.unwrap_or_default(),
                new_position: spec.new_position.unwrap_or_default(),
                fsrs_memory: spec.fsrs_memory,
                fsrs_parameters: std::mem::take(&mut spec.fsrs_parameters),
                fsrs_historical_retention: spec.historical_retention.unwrap_or(0.9),
                fsrs_enabled: spec.fsrs_enabled.unwrap_or(false),
                input,
            });
        }
        let decode = |messages: &[String], what: &str| -> Result<Vec<Vec<u8>>> {
            messages
                .iter()
                .map(|message| unhex(message).with_context(|| format!("\"{what}\"")))
                .collect()
        };
        let (decks, deck_configs) = decode_instant_forecast_decks(
            decode(&line.decks, "decks")?,
            decode(&line.deck_configs, "deck_configs")?,
        )?;
        let review_time_model = match line.review_time_model {
            Some((reference_seconds, grades)) => {
                let grades: Vec<Option<RwkvInstantReviewTimeGrade>> = grades
                    .into_iter()
                    .map(|grade| {
                        grade.map(
                            |(intercept, slope, min_recall, max_recall, fallback_seconds)| {
                                RwkvInstantReviewTimeGrade {
                                    intercept,
                                    slope,
                                    min_recall,
                                    max_recall,
                                    fallback_seconds,
                                }
                            },
                        )
                    })
                    .collect();
                Some(RwkvInstantReviewTimeModel {
                    reference_seconds,
                    grades: grades
                        .try_into()
                        .map_err(|_| anyhow!("\"review_time_model\" needs four grades"))?,
                })
            }
            None => None,
        };
        let config = RwkvInstantForecastConfig {
            days: line.days,
            paths: line.paths,
            scenario_sigma: line.scenario_sigma,
            stratified_answers: line.stratified_answers,
            stratified_scale: line.stratified_scale,
            stratified_bias_sd: line.stratified_bias_sd,
            stratified_review_variance: line.stratified_review_variance,
            report_days: line.report_days,
            seed: line.seed,
            decks,
            deck_configs,
            study_deck_id: line.study_deck_id,
            today: line.today,
            new_cards_ignore_review_limit: line.new_cards_ignore_review_limit,
            fsrs_learning_queues_disabled: line.fsrs_learning_queues_disabled,
            fsrs_short_term_with_steps_enabled: line.fsrs_short_term_with_steps_enabled,
            learn_ahead_secs: line.learn_ahead_secs,
            timing_patterns: line.timing_patterns,
            timing_pattern_success_shares: line
                .timing_pattern_success_shares
                .into_iter()
                .map(|(hard, good, easy)| [0.0, hard, good, easy])
                .collect(),
            review_time_model,
            now_millis: line.now_millis,
            same_day_allowed: line.same_day_allowed,
            min_intervening_reviews: line.min_intervening_reviews,
            min_elapsed_secs: line.min_elapsed_secs,
            refresh_interval: line.refresh_interval,
            approximate_refresh_answers: 0,
            candidate_refresh_enabled: line.candidate_refresh_enabled,
            candidate_refresh_limit: line.candidate_refresh_limit,
            precompute_next_card: line.precompute_next_card,
            review_order: review_order(line.review_order),
            review_model: line.model.into_fork(),
        };
        // Two kinds of progress lines share the output.
        let cancel = self.cancel.clone();
        let out = RefCell::new(out);
        let mut last = Instant::now();
        let mut progress = |current: u32, total: u32| -> std::io::Result<()> {
            if crate::cancel_requested(&cancel) {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::Interrupted,
                    "cancelled",
                ));
            }
            if current >= total || last.elapsed().as_millis() >= 100 {
                last = Instant::now();
                let mut out = out.borrow_mut();
                writeln!(
                    out,
                    "{}",
                    json!({"op": "progress", "of": "forecast_instant_workload", "current": current, "total": total})
                )?;
                out.flush()?;
            }
            Ok(())
        };
        let cancel_day = self.cancel.clone();
        let mut day_progress = |path: u32, day: u32, values: [f32; 5]| -> std::io::Result<()> {
            if crate::cancel_requested(&cancel_day) {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::Interrupted,
                    "cancelled",
                ));
            }
            let mut out = out.borrow_mut();
            writeln!(
                out,
                "{}",
                json!({"op": "progress", "of": "forecast_instant_workload", "path": path, "day": day, "values": values})
            )?;
            out.flush()
        };
        let forecast = self.runtime.forecast_instant_workload_from_warm_up(
            cards,
            config,
            &mut progress,
            &mut day_progress,
        )?;
        crate::collect_memory();
        Ok(forecast_output("forecast_instant_workload", forecast))
    }
}
