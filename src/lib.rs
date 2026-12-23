use pyo3::prelude::*;

#[cfg(unix)]
mod signal;

mod error;
mod ipc_probe;
mod resources;
mod sampler;

use ipc_probe::{IpcStats, SocketStats};
use resources::{ExtendedResourceSnapshot, ResourceSnapshot};
pub use sampler::{BackgroundSampler, Sample, DEFAULT_SAMPLE_CAPACITY};

#[pyfunction]
fn probe_version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

#[pyfunction]
fn snapshot_resources(py: Python<'_>) -> PyResult<ResourceSnapshot> {
    py.detach(resources::snapshot).map_err(Into::into)
}

#[pyfunction]
#[pyo3(signature = (cpu=false, io=false, sockets=false, threads_cpu=false))]
fn snapshot_extended(
    py: Python<'_>,
    cpu: bool,
    io: bool,
    sockets: bool,
    threads_cpu: bool,
) -> PyResult<ExtendedResourceSnapshot> {
    py.detach(|| resources::snapshot_extended(cpu, io, sockets, threads_cpu))
        .map_err(Into::into)
}

#[pyfunction]
fn list_open_fds(py: Python<'_>) -> PyResult<Vec<String>> {
    py.detach(resources::list_fd_paths).map_err(Into::into)
}

#[cfg(unix)]
#[pyfunction]
fn register_signal_pipe(signal_num: i32) -> PyResult<(i32, i32)> {
    signal::register_signal_pipe(signal_num)
}

#[cfg(unix)]
#[pyfunction]
fn unregister_signal_pipe(signal_num: i32) -> PyResult<()> {
    signal::unregister_signal_pipe(signal_num)
}

/// Windows/macOS: (rss_bytes, vms_bytes, open_fds_or_handles) for any pid, or None.
#[cfg(any(windows, target_os = "macos"))]
#[pyfunction]
fn snapshot_pid(py: Python<'_>, pid: u32) -> Option<(u64, u64, u32)> {
    py.detach(|| resources::snapshot_pid(pid))
}

/// Windows only: number of direct child processes of this process.
#[cfg(windows)]
#[pyfunction]
fn count_children(py: Python<'_>) -> u32 {
    py.detach(resources::count_child_processes)
}

#[pymodule]
fn _proctrace_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(probe_version, m)?)?;
    m.add_function(wrap_pyfunction!(snapshot_resources, m)?)?;
    m.add_function(wrap_pyfunction!(snapshot_extended, m)?)?;
    m.add_function(wrap_pyfunction!(list_open_fds, m)?)?;
    #[cfg(unix)]
    m.add_function(wrap_pyfunction!(register_signal_pipe, m)?)?;
    #[cfg(unix)]
    m.add_function(wrap_pyfunction!(unregister_signal_pipe, m)?)?;
    #[cfg(any(windows, target_os = "macos"))]
    m.add_function(wrap_pyfunction!(snapshot_pid, m)?)?;
    #[cfg(windows)]
    m.add_function(wrap_pyfunction!(count_children, m)?)?;
    m.add_class::<ResourceSnapshot>()?;
    m.add_class::<ExtendedResourceSnapshot>()?;
    m.add_class::<BackgroundSampler>()?;
    m.add_class::<IpcStats>()?;
    m.add_class::<SocketStats>()?;
    m.add("DEFAULT_SAMPLE_CAPACITY", sampler::DEFAULT_SAMPLE_CAPACITY)?;
    Ok(())
}
