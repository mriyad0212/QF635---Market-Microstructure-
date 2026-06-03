use pyo3::prelude::*;

mod signer;
mod models;
mod gateway;

use models::{OrderResult, BalanceResult};
use gateway::ExecutionGateway;

#[pymodule]
fn execution(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ExecutionGateway>()?;
    m.add_class::<OrderResult>()?;
    m.add_class::<BalanceResult>()?;
    Ok(())
}
