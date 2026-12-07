use serde::{Deserialize, Deserializer};

/// Reads `null` as the type's default. WAHA sometimes sends `null` for
/// fields its spec marks as required.
pub(crate) fn null_default<'de, D, T>(deserializer: D) -> Result<T, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de> + Default,
{
    Ok(Option::<T>::deserialize(deserializer)?.unwrap_or_default())
}
