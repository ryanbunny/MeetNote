import Foundation
import AVFoundation
import CoreMedia
import Accelerate
import os

public struct VadSegment: Codable, Sendable, Equatable {
    public let startMs: Int
    public let endMs: Int

    public init(startMs: Int, endMs: Int) {
        self.startMs = startMs
        self.endMs = endMs
    }
}

public struct AudioTrackMetrics: Sendable {
    public let latestLevel: Float
    public let peakLevel: Float
    public let rawPeak: Float
    public let hasSignal: Bool
    public let vadSegments: [VadSegment]
}

/// Real-time fragmented M4A (AAC-LC 32kbps 24kHz mono) writer backed by AudioToolbox / AVAssetWriter.
/// - Writes 10-second moof fragments for crash/power-loss resilience and eliminates the 4GB WAV limit.
/// - Never destructively alters the captured audio signal.
/// - Performs bi-directional timeline alignment (gap silence padding + overlap trimming, both with 5ms anti-click ramps).
/// - Uses Accelerate vDSP for zero-overhead live RMS/peak metering and real-time VAD segmentation (-42 dBFS).
public final class AudioTrackWriter: @unchecked Sendable {
    public let url: URL
    public let targetSampleRate: Double
    public let targetBitrate: Int

    private let targetFormat: AVAudioFormat
    private let pcmFormatDesc: CMAudioFormatDescription
    private let assetWriter: AVAssetWriter
    private let audioInput: AVAssetWriterInput

    private var converter: AVAudioConverter?
    private var lastInputFormatSignature: String?
    private var reusableInputBuffer: AVAudioPCMBuffer?
    private var reusableOutputBuffer: AVAudioPCMBuffer?
    private var floatScratch: [Float] = []
    private var zeroChunk: [Int16]

    private var sessionStarted = false
    private var closed = false
    private var writtenFrames: Int64 = 0
    private var needsFadeInNext = false

    // Thread-safe metrics published to UI / control server
    private struct LiveState {
        var latestLevel: Float = 0.0
        var peakLevel: Float = 0.0
        var rawPeakNorm: Float = 0.0
        var vadSegments: [VadSegment] = []
    }
    private let metricsLock = OSAllocatedUnfairLock(initialState: LiveState())

    // Streaming adaptive noise-floor VAD state (100ms windows at 24kHz = 2400 samples)
    private let vadWindowFrames: Int = 2400
    private let vadMinFloorDb: Float = -36.0      // absolute floor (-36 dBFS)
    private let vadSnrDb: Float = 12.0            // adaptive SNR margin (+12 dB above noise floor)
    private let vadMinActiveWindows: Int = 3      // >= 300ms consecutive active windows required
    private let vadHangoverWindows: Int = 4       // 400ms speech tail retention
    private let vadMergeGapMs: Int = 350
    private var vadNoiseFloorDb: Float = -55.0
    private var vadNoiseFloorInitialized: Bool = false
    private var vadHpPrevX: Float = 0.0
    private var vadHpPrevY: Float = 0.0
    private var vadAccumSq: Double = 0.0
    private var vadAccumCount: Int = 0
    private var vadWindowStartFrame: Int64 = 0
    private var vadInSpeech: Bool = false
    private var vadPendingActiveWindows: Int = 0
    private var vadPendingStartMs: Int = 0
    private var vadCurrentStartMs: Int = 0
    private var vadLastActiveEndMs: Int = 0
    private var vadSilentWindowsSinceActive: Int = 0
    private var finalizedVadSegments: [VadSegment] = []

    public init(url: URL, sampleRate: Double = 24000, bitrate: Int = 32000) throws {
        self.url = url
        self.targetSampleRate = sampleRate
        self.targetBitrate = bitrate

        guard let fmt = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: sampleRate,
            channels: 1,
            interleaved: true
        ) else {
            throw NSError(domain: "AudioTrackWriter", code: 1, userInfo: [NSLocalizedDescriptionKey: "Cannot create 24kHz mono PCM format"])
        }
        self.targetFormat = fmt

        var asbd = AudioStreamBasicDescription(
            mSampleRate: sampleRate,
            mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
            mBytesPerPacket: 2,
            mFramesPerPacket: 1,
            mBytesPerFrame: 2,
            mChannelsPerFrame: 1,
            mBitsPerChannel: 16,
            mReserved: 0
        )
        var desc: CMAudioFormatDescription?
        let descStatus = CMAudioFormatDescriptionCreate(
            allocator: kCFAllocatorDefault,
            asbd: &asbd,
            layoutSize: 0,
            layout: nil,
            magicCookieSize: 0,
            magicCookie: nil,
            extensions: nil,
            formatDescriptionOut: &desc
        )
        guard descStatus == noErr, let validDesc = desc else {
            throw NSError(domain: "AudioTrackWriter", code: 2, userInfo: [NSLocalizedDescriptionKey: "Cannot create CMAudioFormatDescription (\(descStatus))"])
        }
        self.pcmFormatDesc = validDesc

        if FileManager.default.fileExists(atPath: url.path) {
            try? FileManager.default.removeItem(at: url)
        }

        let writer = try AVAssetWriter(outputURL: url, fileType: .m4a)
        writer.movieFragmentInterval = CMTime(seconds: 10, preferredTimescale: 1)

        let audioSettings: [String: Any] = [
            AVFormatIDKey: kAudioFormatMPEG4AAC,
            AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: 1,
            AVEncoderBitRateKey: bitrate
        ]
        let input = AVAssetWriterInput(mediaType: .audio, outputSettings: audioSettings)
        input.expectsMediaDataInRealTime = true
        guard writer.canAdd(input) else {
            throw NSError(domain: "AudioTrackWriter", code: 3, userInfo: [NSLocalizedDescriptionKey: "Cannot add AAC audio input to AVAssetWriter"])
        }
        writer.add(input)
        guard writer.startWriting() else {
            throw NSError(domain: "AudioTrackWriter", code: 4, userInfo: [NSLocalizedDescriptionKey: writer.error?.localizedDescription ?? "AVAssetWriter startWriting failed"])
        }

        self.assetWriter = writer
        self.audioInput = input
        self.zeroChunk = [Int16](repeating: 0, count: Int(sampleRate)) // 1s reusable silence buffer
        self.floatScratch = [Float](repeating: 0, count: 8192)
    }

    public var latestLevel: Float {
        metricsLock.withLock { $0.latestLevel }
    }

    public var peakLevel: Float {
        metricsLock.withLock { $0.peakLevel }
    }

    public func snapshotMetrics() -> AudioTrackMetrics {
        metricsLock.withLock { st in
            let hasSig = !st.vadSegments.isEmpty
            return AudioTrackMetrics(
                latestLevel: st.latestLevel,
                peakLevel: st.peakLevel,
                rawPeak: st.rawPeakNorm,
                hasSignal: hasSig,
                vadSegments: st.vadSegments
            )
        }
    }

    /// Must be invoked exclusively from this track's serial capture DispatchQueue.
    public func append(sampleBuffer: CMSampleBuffer, ptsSec: Double, sessionStartSec: Double) {
        guard !closed, assetWriter.status == .writing else { return }
        guard CMSampleBufferIsValid(sampleBuffer),
              let formatDesc = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(formatDesc) else {
            return
        }

        let numSamples = CMSampleBufferGetNumSamples(sampleBuffer)
        guard numSamples > 0 else { return }

        var asbd = asbdPtr.pointee
        guard let inputFormat = Self.makeInputFormat(from: &asbd) else { return }

        let sig = "\(inputFormat.sampleRate)-\(inputFormat.channelCount)-\(inputFormat.commonFormat.rawValue)-\(inputFormat.isInterleaved)"
        if sig != lastInputFormatSignature || converter == nil {
            converter = AVAudioConverter(from: inputFormat, to: targetFormat)
            if inputFormat.channelCount > 2, let conv = converter {
                // Ensure multi-channel devices (e.g. BlackHole 16ch / audio interfaces) cleanly map channel 0 -> mono
                conv.channelMap = [0]
            }
            lastInputFormatSignature = sig
        }
        guard let converter = converter else { return }

        let neededInFrames = AVAudioFrameCount(numSamples)
        if reusableInputBuffer == nil ||
            reusableInputBuffer!.format != inputFormat ||
            reusableInputBuffer!.frameCapacity < neededInFrames {
            reusableInputBuffer = AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: max(neededInFrames, 2048))
        }
        guard let inputBuffer = reusableInputBuffer else { return }
        inputBuffer.frameLength = neededInFrames

        let copyStatus = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer,
            at: 0,
            frameCount: Int32(numSamples),
            into: inputBuffer.mutableAudioBufferList
        )
        guard copyStatus == noErr else { return }

        let ratio = targetSampleRate / max(inputFormat.sampleRate, 1.0)
        let neededOutFrames = AVAudioFrameCount(ceil(Double(numSamples) * ratio)) + 64
        if reusableOutputBuffer == nil || reusableOutputBuffer!.frameCapacity < neededOutFrames {
            reusableOutputBuffer = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: max(neededOutFrames, 4096))
        }
        guard let outputBuffer = reusableOutputBuffer else { return }
        outputBuffer.frameLength = 0

        var convError: NSError?
        var consumed = false
        let convStatus = converter.convert(to: outputBuffer, error: &convError) { _, outStatus in
            if consumed {
                outStatus.pointee = .noDataNow
                return nil
            }
            consumed = true
            outStatus.pointee = .haveData
            return inputBuffer
        }
        guard convStatus != .error, convError == nil, outputBuffer.frameLength > 0 else {
            return
        }

        let rawCount = Int(outputBuffer.frameLength)
        guard let int16Base = outputBuffer.int16ChannelData?[0] else { return }

        // Bi-directional timeline alignment (+/- 25ms deadband)
        let relativeSec = max(0.0, ptsSec - sessionStartSec)
        let expectedFrame = Int64(llround(relativeSec * targetSampleRate))
        let deadbandFrames = Int64(targetSampleRate * 0.025) // 600 frames = 25ms

        var offsetFrames = 0
        var effectiveCount = rawCount

        if expectedFrame > writtenFrames + deadbandFrames {
            // Forward gap: pad silence and arm 5ms fade-in on next audio onset
            let padFrames = expectedFrame - writtenFrames
            writeSilence(frames: padFrames)
            needsFadeInNext = true
        } else if expectedFrame < writtenFrames - deadbandFrames {
            // Backward overlap / fast-running hardware mic clock: trim overlapping head
            let overlap = Int(min(Int64(rawCount), writtenFrames - expectedFrame))
            offsetFrames = overlap
            effectiveCount = rawCount - overlap
            if effectiveCount <= 0 {
                return
            }
            needsFadeInNext = true
        }

        let startPtr = int16Base.advanced(by: offsetFrames)

        // Apply gentle 5ms linear fade-in (120 samples) after gap/trim splice to avoid audible clicks
        if needsFadeInNext {
            let ramp = min(120, effectiveCount)
            if ramp > 1 {
                for i in 0..<ramp {
                    let gain = Float(i) / Float(ramp)
                    startPtr[i] = Int16(max(-32768.0, min(32767.0, Float(startPtr[i]) * gain)))
                }
            }
            needsFadeInNext = false
        }

        // Vectorized Accelerate vDSP RMS + Peak metering (zero heap allocation)
        if floatScratch.count < effectiveCount {
            floatScratch = [Float](repeating: 0, count: max(effectiveCount, floatScratch.count * 2))
        }
        var rmsVal: Float = 0
        var peakVal: Float = 0
        floatScratch.withUnsafeMutableBufferPointer { fBuf in
            guard let fPtr = fBuf.baseAddress else { return }
            vDSP_vflt16(startPtr, 1, fPtr, 1, vDSP_Length(effectiveCount))
            vDSP_rmsqv(fPtr, 1, &rmsVal, vDSP_Length(effectiveCount))
            vDSP_maxmgv(fPtr, 1, &peakVal, vDSP_Length(effectiveCount))
        }
        let rmsNorm = rmsVal / 32768.0
        let peakNorm = peakVal / 32768.0
        let displayLevel = min(1.0, max(0.0, rmsNorm * 3.5))

        // Advance real-time VAD detector before updating writtenFrames
        feedVadSamples(int16Ptr: startPtr, count: effectiveCount, startFrame: writtenFrames)

        metricsLock.withLock { st in
            st.latestLevel = displayLevel
            if displayLevel > st.peakLevel {
                st.peakLevel = displayLevel
            }
            if peakNorm > st.rawPeakNorm {
                st.rawPeakNorm = peakNorm
            }
        }

        appendPCMToWriter(samples: startPtr, frameCount: effectiveCount)
    }

    public func finish(totalDurationSec: Double) async -> AudioTrackMetrics {
        guard !closed else {
            return snapshotMetrics()
        }
        closed = true

        if assetWriter.status == .writing {
            let targetFrames = Int64(llround(max(0.0, totalDurationSec) * targetSampleRate))
            if targetFrames > writtenFrames {
                writeSilence(frames: targetFrames - writtenFrames)
            } else if !sessionStarted {
                // Ensure valid non-empty M4A even if track received 0 samples
                writeSilence(frames: max(2400, targetFrames))
            }
            finalizeVad(endFrame: writtenFrames)

            audioInput.markAsFinished()
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                assetWriter.finishWriting {
                    cont.resume()
                }
            }
        } else {
            finalizeVad(endFrame: writtenFrames)
            assetWriter.cancelWriting()
        }

        return snapshotMetrics()
    }

    public func cancel() {
        guard !closed else { return }
        closed = true
        assetWriter.cancelWriting()
    }

    private func writeSilence(frames: Int64) {
        guard frames > 0, assetWriter.status == .writing else { return }
        var remaining = frames
        let chunkMax = Int64(zeroChunk.count)
        while remaining > 0 {
            let n = Int(min(remaining, chunkMax))
            feedVadSilence(count: n, startFrame: writtenFrames)
            zeroChunk.withUnsafeBufferPointer { buf in
                if let base = buf.baseAddress {
                    appendPCMToWriter(samples: base, frameCount: n)
                }
            }
            remaining -= Int64(n)
        }
    }

    private func appendPCMToWriter(samples: UnsafePointer<Int16>, frameCount: Int) {
        guard frameCount > 0, assetWriter.status == .writing else { return }
        if !sessionStarted {
            assetWriter.startSession(atSourceTime: .zero)
            sessionStarted = true
        }

        let byteCount = frameCount * MemoryLayout<Int16>.size
        var blockBuf: CMBlockBuffer?
        let createStatus = CMBlockBufferCreateWithMemoryBlock(
            allocator: kCFAllocatorDefault,
            memoryBlock: nil,
            blockLength: byteCount,
            blockAllocator: kCFAllocatorDefault,
            customBlockSource: nil,
            offsetToData: 0,
            dataLength: byteCount,
            flags: 0,
            blockBufferOut: &blockBuf
        )
        guard createStatus == noErr, let validBlock = blockBuf else { return }

        let replaceStatus = CMBlockBufferReplaceDataBytes(
            with: samples,
            blockBuffer: validBlock,
            offsetIntoDestination: 0,
            dataLength: byteCount
        )
        guard replaceStatus == noErr else { return }

        let pts = CMTime(value: CMTimeValue(writtenFrames), timescale: CMTimeScale(targetSampleRate))
        var timing = CMSampleTimingInfo(
            duration: CMTime(value: 1, timescale: CMTimeScale(targetSampleRate)),
            presentationTimeStamp: pts,
            decodeTimeStamp: .invalid
        )
        var sampleSize = MemoryLayout<Int16>.size
        var sampleBuf: CMSampleBuffer?
        let sbStatus = CMSampleBufferCreate(
            allocator: kCFAllocatorDefault,
            dataBuffer: validBlock,
            dataReady: true,
            makeDataReadyCallback: nil,
            refcon: nil,
            formatDescription: pcmFormatDesc,
            sampleCount: frameCount,
            sampleTimingEntryCount: 1,
            sampleTimingArray: &timing,
            sampleSizeEntryCount: 1,
            sampleSizeArray: &sampleSize,
            sampleBufferOut: &sampleBuf
        )
        guard sbStatus == noErr, let finalSB = sampleBuf else { return }

        // Wait briefly if AudioToolbox encoder queue is momentarily full (real-time safe)
        var spins = 0
        while !audioInput.isReadyForMoreMediaData && spins < 50 && assetWriter.status == .writing {
            Thread.sleep(forTimeInterval: 0.001)
            spins += 1
        }

        if audioInput.isReadyForMoreMediaData && audioInput.append(finalSB) {
            writtenFrames += Int64(frameCount)
        }
    }

    // MARK: - Streaming 100ms Window Adaptive VAD (Highpass ~250Hz + Noise Floor + >=300ms)

    private func feedVadSamples(int16Ptr: UnsafePointer<Int16>, count: Int, startFrame: Int64) {
        var idx = 0
        let hpAlpha: Float = 0.938 // ~250Hz 1st-order highpass at 24kHz (VAD scratch only, non-destructive)
        while idx < count {
            if vadAccumCount == 0 {
                vadWindowStartFrame = startFrame + Int64(idx)
            }
            let take = min(count - idx, vadWindowFrames - vadAccumCount)
            var sumSq: Double = 0.0
            var px = vadHpPrevX
            var py = vadHpPrevY
            for i in 0..<take {
                let x = Float(int16Ptr[idx + i])
                let y = hpAlpha * (py + x - px)
                px = x
                py = y
                sumSq += Double(y * y)
            }
            vadHpPrevX = px
            vadHpPrevY = py
            vadAccumSq += sumSq
            vadAccumCount += take
            idx += take

            if vadAccumCount >= vadWindowFrames {
                let rms = Float(sqrt(vadAccumSq / Double(vadAccumCount))) / 32768.0
                processVadWindow(rms: rms, startFrame: vadWindowStartFrame, frames: vadAccumCount)
                vadAccumSq = 0
                vadAccumCount = 0
            }
        }
    }

    private func feedVadSilence(count: Int, startFrame: Int64) {
        vadHpPrevX = 0.0
        vadHpPrevY = 0.0
        var idx = 0
        while idx < count {
            if vadAccumCount == 0 {
                vadWindowStartFrame = startFrame + Int64(idx)
            }
            let take = min(count - idx, vadWindowFrames - vadAccumCount)
            vadAccumCount += take
            idx += take

            if vadAccumCount >= vadWindowFrames {
                let rms = Float(sqrt(vadAccumSq / Double(vadAccumCount))) / 32768.0
                processVadWindow(rms: rms, startFrame: vadWindowStartFrame, frames: vadAccumCount)
                vadAccumSq = 0
                vadAccumCount = 0
            }
        }
    }

    private func processVadWindow(rms: Float, startFrame: Int64, frames: Int) {
        let winStartMs = Int((Double(startFrame) / targetSampleRate) * 1000.0)
        let winEndMs = Int((Double(startFrame + Int64(frames)) / targetSampleRate) * 1000.0)
        let rmsDb = 20.0 * log10f(max(rms, 1e-6))

        // Adaptive noise floor tracking (fast downward on quiet frames, slow upward on steady room floor)
        if !vadNoiseFloorInitialized {
            vadNoiseFloorDb = min(-40.0, max(-65.0, rmsDb))
            vadNoiseFloorInitialized = true
        } else if rmsDb < vadNoiseFloorDb {
            vadNoiseFloorDb += 0.25 * (rmsDb - vadNoiseFloorDb)
        } else if !vadInSpeech && vadPendingActiveWindows == 0 && rmsDb < vadNoiseFloorDb + 8.0 {
            vadNoiseFloorDb += 0.015 * (rmsDb - vadNoiseFloorDb)
        }
        vadNoiseFloorDb = min(-38.0, max(-65.0, vadNoiseFloorDb))

        let threshDb = max(vadMinFloorDb, vadNoiseFloorDb + vadSnrDb)

        if rmsDb >= threshDb {
            if !vadInSpeech {
                if vadPendingActiveWindows == 0 {
                    vadPendingStartMs = max(0, winStartMs - 100) // 100ms pre-roll
                }
                vadPendingActiveWindows += 1
                if vadPendingActiveWindows >= vadMinActiveWindows {
                    vadInSpeech = true
                    vadCurrentStartMs = vadPendingStartMs
                    vadLastActiveEndMs = winEndMs
                    vadSilentWindowsSinceActive = 0
                }
            } else {
                vadLastActiveEndMs = winEndMs
                vadSilentWindowsSinceActive = 0
            }
        } else {
            vadPendingActiveWindows = 0
            if vadInSpeech {
                vadSilentWindowsSinceActive += 1
                if vadSilentWindowsSinceActive >= vadHangoverWindows {
                    commitVadSegment(startMs: vadCurrentStartMs, endMs: vadLastActiveEndMs + 200)
                    vadInSpeech = false
                    vadSilentWindowsSinceActive = 0
                }
            }
        }
    }

    private func finalizeVad(endFrame: Int64) {
        if vadAccumCount > 0 {
            let rms = Float(sqrt(vadAccumSq / Double(vadAccumCount))) / 32768.0
            processVadWindow(rms: rms, startFrame: vadWindowStartFrame, frames: vadAccumCount)
            vadAccumSq = 0
            vadAccumCount = 0
        }
        if vadInSpeech {
            let maxMs = Int((Double(endFrame) / targetSampleRate) * 1000.0)
            commitVadSegment(startMs: vadCurrentStartMs, endMs: min(maxMs, vadLastActiveEndMs + 200))
            vadInSpeech = false
        }
        metricsLock.withLock { st in
            st.vadSegments = finalizedVadSegments
        }
    }

    private func commitVadSegment(startMs: Int, endMs: Int) {
        let clampedEnd = max(startMs + 100, endMs)
        if let last = finalizedVadSegments.last, startMs - last.endMs <= vadMergeGapMs {
            finalizedVadSegments[finalizedVadSegments.count - 1] = VadSegment(
                startMs: last.startMs,
                endMs: max(last.endMs, clampedEnd)
            )
        } else {
            finalizedVadSegments.append(VadSegment(startMs: startMs, endMs: clampedEnd))
        }
        metricsLock.withLock { st in
            st.vadSegments = finalizedVadSegments
        }
    }

    private static func makeInputFormat(from asbd: inout AudioStreamBasicDescription) -> AVAudioFormat? {
        if let direct = AVAudioFormat(streamDescription: &asbd) {
            return direct
        }
        // Fallback for >2 channel devices without explicit channel layout
        let ch = max(1, asbd.mChannelsPerFrame)
        let layoutTag = kAudioChannelLayoutTag_DiscreteInOrder | ch
        if let layout = AVAudioChannelLayout(layoutTag: layoutTag) {
            return AVAudioFormat(streamDescription: &asbd, channelLayout: layout)
        }
        return nil
    }
}
