use pyo3::prelude::*;

mod calc;
use calc::{Aggregator, MarketState};

#[pymodule]
fn aggregator(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Aggregator>()?;
    m.add_class::<MarketState>()?;
    Ok(())
}
