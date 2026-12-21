use pyo3::prelude::*;
use std::sync::atomic::{AtomicI32, Ordering};
use std::sync::{Mutex, OnceLock};

const MAX_SIGNALS: usize = 128;

#[allow(clippy::declare_interior_mutable_const)]
const INIT_FD: AtomicI32 = AtomicI32::new(-1);
static PIPE_WRITE_FDS: [AtomicI32; MAX_SIGNALS] = [INIT_FD; MAX_SIGNALS];

#[derive(Clone, Copy)]
struct SignalState {
    prev_action: libc::sigaction,
    write_fd: i32,
}

static SIGNAL_STATES: OnceLock<Mutex<[Option<SignalState>; MAX_SIGNALS]>> = OnceLock::new();

fn signal_states() -> &'static Mutex<[Option<SignalState>; MAX_SIGNALS]> {
    SIGNAL_STATES.get_or_init(|| Mutex::new([None; MAX_SIGNALS]))
}

extern "C" fn handle_signal(signum: libc::c_int) {
    if signum >= 0 && (signum as usize) < MAX_SIGNALS {
        let fd = PIPE_WRITE_FDS[signum as usize].load(Ordering::Relaxed);
        if fd >= 0 {
            unsafe {
                libc::write(fd, b"\x01".as_ptr() as *const libc::c_void, 1);
            }
        }
    }
}

fn create_nonblocking_pipe() -> std::io::Result<(i32, i32)> {
    let mut fds = [0i32; 2];

    #[cfg(target_os = "linux")]
    let ret = unsafe {
        libc::pipe2(fds.as_mut_ptr(), libc::O_NONBLOCK | libc::O_CLOEXEC)
    };

    #[cfg(not(target_os = "linux"))]
    let ret = {
        // macOS/BSD lack pipe2: create a plain pipe and set the flags with fcntl
        let ret = unsafe { libc::pipe(fds.as_mut_ptr()) };
        if ret == 0 {
            for fd in &fds {
                unsafe {
                    libc::fcntl(*fd, libc::F_SETFL, libc::O_NONBLOCK);
                    libc::fcntl(*fd, libc::F_SETFD, libc::FD_CLOEXEC);
                }
            }
        }
        ret
    };

    if ret != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok((fds[0], fds[1]))
}

#[pyfunction]
pub fn register_signal_pipe(signal_num: i32) -> PyResult<(i32, i32)> {
    if signal_num <= 0 || (signal_num as usize) >= MAX_SIGNALS {
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "Invalid signal number: {signal_num} (must be 1..{MAX_SIGNALS})"
        )));
    }

    let mut states = signal_states()
        .lock()
        .unwrap_or_else(|e| e.into_inner());

    let (read_fd, write_fd) = create_nonblocking_pipe().map_err(|e| {
        pyo3::exceptions::PyOSError::new_err(format!("pipe failed: {e}"))
    })?;

    let sig_idx = signal_num as usize;

    if let Some(mut existing) = states[sig_idx] {
        // Handler is already installed; swap the pipe FD first, then close the old FD
        // while preserving the original pre-proctrace sigaction.
        PIPE_WRITE_FDS[sig_idx].store(write_fd, Ordering::SeqCst);
        unsafe {
            libc::close(existing.write_fd);
        }
        existing.write_fd = write_fd;
        states[sig_idx] = Some(existing);
        return Ok((read_fd, write_fd));
    }

    let action = libc::sigaction {
        sa_sigaction: handle_signal as *const () as libc::sighandler_t,
        sa_mask: unsafe { std::mem::zeroed() },
        sa_flags: libc::SA_RESTART,
        #[cfg(target_os = "linux")]
        sa_restorer: None,
    };

    // Publish write_fd before installing the handler so an immediate signal sees a valid FD.
    PIPE_WRITE_FDS[sig_idx].store(write_fd, Ordering::SeqCst);
    let mut prev_action: libc::sigaction = unsafe { std::mem::zeroed() };
    let ret = unsafe { libc::sigaction(signal_num, &action, &mut prev_action) };

    if ret != 0 {
        let err = std::io::Error::last_os_error();
        PIPE_WRITE_FDS[sig_idx].store(-1, Ordering::SeqCst);
        unsafe {
            libc::close(write_fd);
            libc::close(read_fd);
        }
        return Err(pyo3::exceptions::PyOSError::new_err(format!(
            "sigaction failed: {err}"
        )));
    }

    states[sig_idx] = Some(SignalState {
        prev_action,
        write_fd,
    });

    Ok((read_fd, write_fd))
}

#[pyfunction]
pub fn unregister_signal_pipe(signal_num: i32) -> PyResult<()> {
    if signal_num <= 0 || (signal_num as usize) >= MAX_SIGNALS {
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "Invalid signal number: {signal_num} (must be 1..{MAX_SIGNALS})"
        )));
    }

    let mut states = signal_states()
        .lock()
        .unwrap_or_else(|e| e.into_inner());

    let sig_idx = signal_num as usize;
    let Some(prev_state) = states[sig_idx].take() else {
        return Ok(());
    };

    let mut current: libc::sigaction = unsafe { std::mem::zeroed() };
    let current_ret = unsafe { libc::sigaction(signal_num, std::ptr::null(), &mut current) };
    if current_ret != 0
        || current.sa_sigaction == handle_signal as *const () as libc::sighandler_t
    {
        let ret = unsafe {
            libc::sigaction(signal_num, &prev_state.prev_action, std::ptr::null_mut())
        };
        if ret != 0 {
            let err = std::io::Error::last_os_error();
            states[sig_idx] = Some(prev_state);
            return Err(pyo3::exceptions::PyOSError::new_err(format!(
                "sigaction restore failed: {err}"
            )));
        }
    }

    PIPE_WRITE_FDS[sig_idx].swap(-1, Ordering::SeqCst);
    unsafe {
        libc::close(prev_state.write_fd);
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_create_nonblocking_pipe() {
        let (r, w) = create_nonblocking_pipe().unwrap();
        assert!(r >= 0);
        assert!(w >= 0);
        unsafe {
            libc::close(r);
            libc::close(w);
        }
    }

    #[test]
    fn test_invalid_signal_num() {
        assert!(register_signal_pipe(0).is_err());
        assert!(register_signal_pipe(-1).is_err());
        assert!(register_signal_pipe(200).is_err());
        assert!(unregister_signal_pipe(0).is_err());
        assert!(unregister_signal_pipe(-1).is_err());
        assert!(unregister_signal_pipe(200).is_err());
    }

    #[test]
    fn test_register_and_unregister_restores_handler_and_closes_write_fd() {
        let sig = libc::SIGUSR1;
        let sig_idx = sig as usize;

        // Idempotent when nothing is registered
        unregister_signal_pipe(sig).unwrap();

        let (r, w) = register_signal_pipe(sig).unwrap();
        assert_eq!(PIPE_WRITE_FDS[sig_idx].load(Ordering::SeqCst), w);

        unregister_signal_pipe(sig).unwrap();
        assert_eq!(PIPE_WRITE_FDS[sig_idx].load(Ordering::SeqCst), -1);

        // write_fd should now be closed
        let fcntl_ret = unsafe { libc::fcntl(w, libc::F_GETFD) };
        assert_eq!(fcntl_ret, -1);

        // Current handler should be restored (not handle_signal)
        let mut current: libc::sigaction = unsafe { std::mem::zeroed() };
        assert_eq!(unsafe { libc::sigaction(sig, std::ptr::null(), &mut current) }, 0);
        assert_ne!(
            current.sa_sigaction,
            handle_signal as *const () as libc::sighandler_t
        );

        unsafe {
            libc::close(r);
        }
    }

    #[test]
    fn test_reregister_preserves_original_handler_and_closes_old_write_fd() {
        let sig = libc::SIGUSR2;
        let (r1, w1) = register_signal_pipe(sig).unwrap();
        let (r2, w2) = register_signal_pipe(sig).unwrap();

        assert_eq!(unsafe { libc::fcntl(w1, libc::F_GETFD) }, -1);
        assert_ne!(unsafe { libc::fcntl(w2, libc::F_GETFD) }, -1);

        unregister_signal_pipe(sig).unwrap();
        assert_eq!(unsafe { libc::fcntl(w2, libc::F_GETFD) }, -1);

        let mut current: libc::sigaction = unsafe { std::mem::zeroed() };
        assert_eq!(unsafe { libc::sigaction(sig, std::ptr::null(), &mut current) }, 0);
        assert_ne!(
            current.sa_sigaction,
            handle_signal as *const () as libc::sighandler_t
        );

        unsafe {
            libc::close(r1);
            libc::close(r2);
        }
    }
}