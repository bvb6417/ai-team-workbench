//! Offline voice synthesis. The Android client uses its own TTS if a voice isn't available.
use anyhow::Result;
use serde_json::{Value as V, json};

#[cfg(windows)]
pub fn voices() -> Result<V> {
    use windows::Media::SpeechSynthesis::SpeechSynthesizer;
    let all = SpeechSynthesizer::AllVoices()?;
    let mut list = Vec::new();
    for i in 0..all.Size()? {
        let v = all.GetAt(i)?;
        list.push(json!({"id":v.Id()?.to_string_lossy(),"label":v.DisplayName()?.to_string_lossy(),"language":v.Language()?.to_string_lossy()}));
    }
    let first = list
        .iter()
        .find(|e| e["language"] == "zh-CN")
        .or(list.first())
        .map(|e| e["id"].clone());
    Ok(
        json!({"ok":true,"available":first.is_some(),"default_voice":first,"default_rate":"+10%","voices":list}),
    )
}
#[cfg(windows)]
pub fn audio(d: &V) -> Result<Vec<u8>> {
    use crate::storage::st;
    use windows::{
        Media::SpeechSynthesis::SpeechSynthesizer,
        Storage::Streams::{Buffer, DataReader, InputStreamOptions},
        core::HSTRING,
    };
    let text = st(d, "text").trim();
    anyhow::ensure!(
        !text.is_empty() && text.chars().count() <= 800,
        "朗读文本长度不合适"
    );
    let synth = SpeechSynthesizer::new()?;
    let voices = SpeechSynthesizer::AllVoices()?;
    for i in 0..voices.Size()? {
        let voice = voices.GetAt(i)?;
        if voice.Id()?.to_string_lossy() == st(d, "voice") {
            synth.SetVoice(&voice)?;
            break;
        }
        if voice.Language()?.to_string_lossy() == "zh-CN" {
            synth.SetVoice(&voice)?
        }
    }
    let rate = st(d, "rate")
        .trim_end_matches('%')
        .parse::<i32>()
        .unwrap_or(10)
        .clamp(-40, 100);
    synth.Options()?.SetSpeakingRate(1. + rate as f64 / 100.)?;
    let wave = synth
        .SynthesizeTextToStreamAsync(&HSTRING::from(text))?
        .get()?;
    let size = u32::try_from(wave.Size()?)?;
    anyhow::ensure!(size < 24000000, "合成音频过大");
    let buf = wave
        .ReadAsync(&Buffer::Create(size)?, size, InputStreamOptions::None)?
        .get()?;
    let mut data = vec![0; buf.Length()? as usize];
    DataReader::FromBuffer(&buf)?.ReadBytes(&mut data)?;
    Ok(data)
}
#[cfg(not(windows))]
pub fn voices() -> Result<V> {
    Ok(json!({"ok":true,"available":false,"voices":[]}))
}
#[cfg(not(windows))]
pub fn audio(_: &V) -> Result<Vec<u8>> {
    anyhow::bail!("使用手机本地语音")
}
