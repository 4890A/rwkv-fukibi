// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

pub trait Message: Sized {
    fn decode(_buf: &[u8]) -> Result<Self, DecodeError> {
        Err(DecodeError)
    }
}

#[derive(Debug)]
pub struct DecodeError;

impl std::fmt::Display for DecodeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "prost unavailable")
    }
}

impl std::error::Error for DecodeError {}
