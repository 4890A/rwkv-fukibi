// Copyright: Ankitects Pty Ltd and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! In place of the fork's `anki` crate for the WebAssembly engine: its
//! `rslib/src/rwkv` (put here by build.rs) and the little of the rest of the
//! crate that code uses. The FSRS helpers in `scheduler::fsrs` and
//! `relative_overdueness` are copied from the fork's
//! `rslib/src/scheduler/fsrs` and `rslib/src/scheduler/rwkv.rs` as they are.

#![allow(dead_code, unused_imports, unused_variables)]

#[link(wasm_import_module = "env")]
extern "C" {
    /// The host's, as the engine itself asks it (engine/wasm/src/lib.rs).
    fn rwkv_cancelled() -> i32;
}

/// Whether the caller has asked to stop the request under way. Asked by the
/// workload jobs at every day they simulate (build.rs puts the question in).
pub(crate) fn stop_asked() -> bool {
    // SAFETY: the host's function takes nothing and returns a number.
    unsafe { rwkv_cancelled() != 0 }
}

pub mod card {
    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    #[repr(u8)]
    pub enum CardType {
        New = 0,
        Learn = 1,
        Review = 2,
        Relearn = 3,
    }

    #[derive(Clone, Copy, Debug, Default, PartialEq)]
    pub struct FsrsMemoryState {
        pub stability: f32,
        pub stability_internal: f32,
        pub stability_fast: Option<f32>,
        pub difficulty: f32,
    }
}

pub mod deckconfig {
    pub use anki_proto::deck_config::deck_config::config::ReviewCardOrder;

    #[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
    pub struct DeckConfigId(pub i64);

    #[derive(Clone, Debug, Default)]
    pub struct DeckConfigInner {
        pub reviews_per_day: u32,
        pub new_per_day: u32,
        pub rwkv_review_minimum_reviews_per_day: u32,
    }

    #[derive(Clone, Debug, Default)]
    pub struct DeckConfig {
        pub id: DeckConfigId,
        pub name: String,
        pub inner: DeckConfigInner,
    }

    impl From<anki_proto::deck_config::DeckConfig> for DeckConfig {
        fn from(v: anki_proto::deck_config::DeckConfig) -> Self {
            Self {
                id: DeckConfigId(v.id),
                name: v.name,
                inner: DeckConfigInner::default(),
            }
        }
    }

    impl prost::Message for DeckConfig {}
}

pub mod decks {
    #[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
    pub struct DeckId(pub i64);

    #[derive(Clone, Debug, Default)]
    pub struct NativeDeckName(pub String);

    impl NativeDeckName {
        pub fn from_human_name(s: impl Into<String>) -> Self {
            Self(s.into())
        }
        pub fn as_str(&self) -> &str {
            &self.0
        }
        pub fn as_native_str(&self) -> &str {
            &self.0
        }
    }

    #[derive(Clone, Debug, Default)]
    pub struct NormalDeck {
        pub config_id: i64,
    }

    #[derive(Clone, Debug, Default)]
    pub struct Deck {
        pub id: DeckId,
        pub name: NativeDeckName,
        pub normal: NormalDeck,
    }

    impl Deck {
        pub fn new_normal() -> Self {
            Self::default()
        }
        pub fn normal_mut(&mut self) -> Option<&mut NormalDeck> {
            Some(&mut self.normal)
        }
    }

    impl From<anki_proto::decks::Deck> for Deck {
        fn from(v: anki_proto::decks::Deck) -> Self {
            Self {
                id: DeckId(v.id),
                name: NativeDeckName(v.name),
                normal: NormalDeck::default(),
            }
        }
    }

    impl prost::Message for Deck {}
}

pub mod scheduler {
    pub mod rwkv {
        pub(crate) fn relative_overdueness(retrievability: f32, target_retention: f32) -> f32 {
            retrievability / target_retention.max(0.0001)
        }
    }

    pub mod fsrs {
        use std::io;

        use fsrs::FSRS;

        pub(crate) fn legacy_fsrs_params(params: &[f32]) -> &[f32] {
            if params.is_empty() {
                &fsrs::FSRS6_DEFAULT_PARAMETERS
            } else {
                params
            }
        }

        pub(crate) fn uses_fractional_intervals(params: &[f32]) -> bool {
            params.len() == fsrs::DEFAULT_PARAMETERS.len()
        }

        pub mod memory_state {
            use std::io;

            use fsrs::MemoryState;
            use fsrs::FSRS;

            use super::legacy_fsrs_params;
            use crate::card::FsrsMemoryState;

            pub(crate) fn fsrs_memory_state_for_params(
                params: &[f32],
                memory_state: MemoryState,
            ) -> io::Result<FsrsMemoryState> {
                let fsrs = FSRS::new(legacy_fsrs_params(params))
                    .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e.to_string()))?;
                let stability = fsrs.s90(memory_state);
                Ok(FsrsMemoryState {
                    stability,
                    stability_internal: memory_state.stability,
                    stability_fast: Some(memory_state.stability_fast),
                    difficulty: memory_state.difficulty,
                })
            }
        }

        pub mod simulator {
            use std::io;

            pub(crate) fn normalized_fsrs_parameters(params: &[f32]) -> io::Result<Vec<f32>> {
                let converted = match params.len() {
                    0 => fsrs::DEFAULT_PARAMETERS.to_vec(),
                    17 => {
                        let mut parameters = params.to_vec();
                        parameters[4] = parameters[5].mul_add(2.0, parameters[4]);
                        parameters[5] = parameters[5].mul_add(3.0, 1.0).ln() / 3.0;
                        parameters[6] += 0.5;
                        parameters.extend_from_slice(&[0.0, 0.0, 0.0, fsrs::FSRS5_DEFAULT_DECAY]);
                        parameters
                    }
                    19 => {
                        let mut parameters = params.to_vec();
                        parameters.extend_from_slice(&[0.0, fsrs::FSRS5_DEFAULT_DECAY]);
                        parameters
                    }
                    21 | 34 => params.to_vec(),
                    _ => {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidInput,
                            "invalid FSRS parameter count",
                        ));
                    }
                };
                if converted.iter().any(|w| !w.is_finite()) {
                    Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "invalid FSRS parameter values",
                    ))
                } else {
                    Ok(converted)
                }
            }
        }
    }
}

include!(concat!(env!("OUT_DIR"), "/rwkv_entry.rs"));
