use std::collections::VecDeque;

#[derive(Debug, Clone)]
pub struct TimestampedFrame {
    pub seq: u64,
    pub timestamp_ms: u64,
    pub rms: f32,
    pub voiced: bool,
    pub samples: Vec<f32>,
}

/// Ephemeral in-memory timestamped PCM frame ring buffer (DIVE2.md §Voice / AmphionLive).
///
/// Preserves ~1.5s of 16 kHz frames across utterance and barge-in boundaries, tracking
/// `last_consumed_seq` so replaying across an interruption boundary recovers opening words
/// like "no, Ahmed" without ever dropping "no" or duplicating earlier already-transcribed audio.
#[derive(Debug, Clone)]
pub struct AudioRingBuffer {
    frames: VecDeque<TimestampedFrame>,
    capacity: usize,
    next_seq: u64,
    last_consumed_seq: u64,
}

impl AudioRingBuffer {
    pub fn new(capacity_frames: usize) -> Self {
        let cap = capacity_frames.max(4);
        Self {
            frames: VecDeque::with_capacity(cap + 1),
            capacity: cap,
            next_seq: 1,
            last_consumed_seq: 0,
        }
    }

    pub fn push(&mut self, timestamp_ms: u64, rms: f32, voiced: bool, samples: Vec<f32>) -> u64 {
        let seq = self.next_seq;
        self.next_seq += 1;
        if self.frames.len() >= self.capacity {
            self.frames.pop_front();
        }
        self.frames.push_back(TimestampedFrame {
            seq,
            timestamp_ms,
            rms,
            voiced,
            samples,
        });
        seq
    }

    pub fn mark_consumed(&mut self, seq: u64) {
        if seq > self.last_consumed_seq {
            self.last_consumed_seq = seq;
        }
    }

    pub fn last_consumed_seq(&self) -> u64 {
        self.last_consumed_seq
    }

    pub fn len(&self) -> usize {
        self.frames.len()
    }

    pub fn is_empty(&self) -> bool {
        self.frames.is_empty()
    }

    /// Returns only unconsumed frames (`seq > last_consumed_seq`), capped to the newest `max_frames`,
    /// and marks them consumed so a subsequent replay can never double-feed the same audio.
    pub fn take_unconsumed_for_replay(&mut self, max_frames: usize) -> Vec<TimestampedFrame> {
        let floor = self.last_consumed_seq;
        let matching: Vec<TimestampedFrame> = self
            .frames
            .iter()
            .filter(|f| f.seq > floor)
            .cloned()
            .collect();
        let start = matching.len().saturating_sub(max_frames.max(1));
        let slice = matching[start..].to_vec();
        if let Some(last) = slice.last() {
            self.last_consumed_seq = self.last_consumed_seq.max(last.seq);
        }
        slice
    }

    /// Flattens unconsumed replay frames into a contiguous 16 kHz PCM vector ready for STT feeding.
    pub fn take_unconsumed_pcm(&mut self, max_frames: usize) -> Vec<f32> {
        let frames = self.take_unconsumed_for_replay(max_frames);
        let total: usize = frames.iter().map(|f| f.samples.len()).sum();
        let mut pcm = Vec::with_capacity(total);
        for f in frames {
            pcm.extend_from_slice(&f.samples);
        }
        pcm
    }

    /// Returns true only when recent frames contain sustained voiced speech (preventing brief
    /// ambient bangs, keyboard clacks, or transient background noises from triggering interruption).
    pub fn has_sustained_speech(&self, lookback_frames: usize, min_voiced: usize, min_rms: f32) -> bool {
        let voiced_count = self
            .frames
            .iter()
            .rev()
            .take(lookback_frames.max(1))
            .filter(|f| f.voiced && f.rms >= min_rms)
            .count();
        voiced_count >= min_voiced.max(1)
    }

    /// Clears ephemeral audio memory (never touches disk).
    pub fn clear(&mut self) {
        self.frames.clear();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn replays_only_unconsumed_frames_across_interruption_boundary() {
        let mut ring = AudioRingBuffer::new(16);
        let s1 = ring.push(0, 0.05, true, vec![1.0; 4]);
        let s2 = ring.push(32, 0.06, true, vec![2.0; 4]);
        ring.mark_consumed(s2);

        // Interruption speech ("no, Ahmed") arrives right across the boundary
        let _s3 = ring.push(64, 0.08, true, vec![3.0; 4]);
        let s4 = ring.push(96, 0.09, true, vec![4.0; 4]);

        let replay = ring.take_unconsumed_for_replay(12);
        assert_eq!(replay.len(), 2);
        assert_eq!(replay[0].samples, vec![3.0; 4]);
        assert_eq!(replay[1].samples, vec![4.0; 4]);
        assert!(replay[0].seq > s1);
        assert_eq!(ring.last_consumed_seq(), s4);

        // Replaying again immediately returns ZERO duplicate frames!
        assert!(ring.take_unconsumed_for_replay(12).is_empty());
    }

    #[test]
    fn ignores_single_frame_background_transient_for_interruption() {
        let mut ring = AudioRingBuffer::new(16);
        ring.push(0, 0.002, false, vec![0.0; 4]);
        ring.push(32, 0.12, true, vec![0.2; 4]); // single desk thump
        ring.push(64, 0.002, false, vec![0.0; 4]);
        assert!(!ring.has_sustained_speech(6, 3, 0.015));

        ring.push(96, 0.05, true, vec![0.1; 4]);
        ring.push(128, 0.06, true, vec![0.1; 4]);
        ring.push(160, 0.05, true, vec![0.1; 4]);
        assert!(ring.has_sustained_speech(6, 3, 0.015));
    }
}
