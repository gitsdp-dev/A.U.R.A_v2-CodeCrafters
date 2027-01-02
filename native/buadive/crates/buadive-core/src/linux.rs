//! Keep GLib's main context and process-global toolkit state out of Rune and Tokio.
//! Workers receive data over private pipes. No scripts or user content go to disk.
use anyhow::{Context, Result, ensure};
use parking_lot::Mutex;
use serde::de::DeserializeOwned;
use serde_json::Value;
use std::{
    io::{BufRead, BufReader, Read, Write},
    os::{fd::OwnedFd, unix::net::UnixStream},
    process::{Child, Command},
    time::Duration,
};

pub fn python(script: &str) -> Command {
    let mut cmd = Command::new("python3");
    cmd.args(["-I", "-u", "-c", script]);
    cmd
}

struct Process {
    child: Child,
    pipe: BufReader<UnixStream>,
}
impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

pub struct Worker {
    script: &'static str,
    timeout: u64,
    process: Mutex<Option<Process>>,
}

impl Worker {
    pub const fn new(script: &'static str, timeout: u64) -> Self {
        Self {
            script,
            timeout,
            process: Mutex::new(None),
        }
    }
    pub fn call<T: DeserializeOwned>(&self, request: Value) -> Result<T> {
        self.exchange(request, &mut [])
    }
    pub fn exchange<T: DeserializeOwned>(&self, request: Value, bytes: &mut [u8]) -> Result<T> {
        let mut slot = self.process.lock();
        if slot.is_none() {
            let (client, server) = UnixStream::pair()?;
            client.set_read_timeout(Some(Duration::from_secs(self.timeout)))?;
            client.set_write_timeout(Some(Duration::from_secs(2)))?;
            let script = format!("{}\n{}", self.script, include_str!("worker.py"));
            let child = python(&script)
                .stdin(OwnedFd::from(server.try_clone()?))
                .stdout(OwnedFd::from(server))
                .spawn()
                .context("Install Python 3 and PyGObject")?;
            *slot = Some(Process {
                child,
                pipe: BufReader::new(client),
            });
        }
        let mut proc = slot.take().unwrap();
        writeln!(proc.pipe.get_mut(), "{request}")?;
        let mut line = String::new();
        ensure!(
            proc.pipe.read_line(&mut line)? > 0,
            "Linux worker exited. Check Python GI dependencies."
        );
        let response: Value = serde_json::from_str(&line)?;
        if let Some(error) = response["error"].as_str() {
            *slot = Some(proc);
            anyhow::bail!("{error}");
        }
        proc.pipe.read_exact(bytes)?;
        *slot = Some(proc);
        Ok(serde_json::from_value(response["ok"].clone())?)
    }
}
