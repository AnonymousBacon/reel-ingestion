// reelkit: on-device speech-to-text and OCR for the reel pipeline (macOS 26+, Apple silicon).
// Reads one JSON job per stdin line, writes one JSON result per stdout line, in completion order.
//   {"id":"X","audio":"/path/audio.wav"}  -> {"id":"X","segments":[{"t":0.0,"text":"...","conf":0.93}]}
//   {"id":"X","images":["/path/a.jpg"]}   -> {"id":"X","ocr":[["line", ...]]}
// Audio must be WAV: AVAudioFile can't open the fragmented MP4 audio Instagram serves.
// A failed job returns {"id":"X","error":"..."} and never stops the others.
import AVFoundation
import Foundation
import Speech
import Vision

struct Job: Decodable { let id: String; let audio: String?; let images: [String]? }
struct Seg: Encodable { let t: Double; let text: String; let conf: Double }
struct Out: Encodable { let id: String; var segments: [Seg]? = nil; var ocr: [[String]]? = nil; var error: String? = nil }

func makeTranscriber() -> SpeechTranscriber {
    SpeechTranscriber(locale: Locale(identifier: "en_US"), transcriptionOptions: [], reportingOptions: [],
                      attributeOptions: [.audioTimeRange, .transcriptionConfidence])
}

func transcribe(_ path: String) async throws -> [Seg] {
    let file = try AVAudioFile(forReading: URL(fileURLWithPath: path))
    let transcriber = makeTranscriber()
    let analyzer = SpeechAnalyzer(modules: [transcriber])
    let collect = Task { () throws -> [Seg] in
        var segs: [Seg] = []
        for try await r in transcriber.results where r.isFinal {
            let text = String(r.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { continue }
            let confs = r.text.runs.compactMap { $0.transcriptionConfidence }
            let mean = confs.isEmpty ? 1.0 : confs.reduce(0, +) / Double(confs.count)
            segs.append(Seg(t: (r.range.start.seconds * 10).rounded() / 10, text: text, conf: (mean * 100).rounded() / 100))
        }
        return segs
    }
    do {
        if let end = try await analyzer.analyzeSequence(from: file) {
            try await analyzer.finalizeAndFinish(through: end)
        } else {
            await analyzer.cancelAndFinishNow()
        }
    } catch {
        await analyzer.cancelAndFinishNow()
        collect.cancel()
        throw error
    }
    return try await collect.value
}

func ocr(_ path: String) async throws -> [String] {
    var req = RecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false          // names, commands and URLs must survive as written
    let found = try await req.perform(on: URL(fileURLWithPath: path))
    return found.compactMap { o in
        guard let c = o.topCandidates(1).first, c.confidence >= 0.4 else { return nil }
        return c.string
    }
}

func run(_ job: Job) async -> Out {
    do {
        if let a = job.audio { return Out(id: job.id, segments: try await transcribe(a)) }
        var all: [[String]] = []
        for p in job.images ?? [] { all.append((try? await ocr(p)) ?? []) }
        return Out(id: job.id, ocr: all)
    } catch { return Out(id: job.id, error: "\(error)") }
}

@main struct Main {
    static func main() async throws {
        let args = CommandLine.arguments
        let width = args.count > 1 ? max(1, Int(args[1]) ?? 4) : 4
        var jobs: [Job] = []
        while let line = readLine() {
            if let d = line.data(using: .utf8), let j = try? JSONDecoder().decode(Job.self, from: d) { jobs.append(j) }
        }
        if jobs.contains(where: { $0.audio != nil }),
           let req = try await AssetInventory.assetInstallationRequest(supporting: [makeTranscriber()]) {
            FileHandle.standardError.write(Data("installing Apple's English speech model (first run only)\n".utf8))
            try await req.downloadAndInstall()
        }
        await withTaskGroup(of: Out.self) { group in
            var next = 0
            while next < min(width, jobs.count) { let j = jobs[next]; next += 1; group.addTask { await run(j) } }
            while let out = await group.next() {
                if let d = try? JSONEncoder().encode(out) { FileHandle.standardOutput.write(d + Data("\n".utf8)) }
                if next < jobs.count { let j = jobs[next]; next += 1; group.addTask { await run(j) } }
            }
        }
    }
}
