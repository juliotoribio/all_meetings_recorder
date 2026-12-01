import AppKit
import CryptoKit
import SwiftUI

/// Actualizaciones de la app descargada (.dmg).
///
/// Pregunta a GitHub cuál es la última versión (no envía ningún dato de las reuniones).
/// Al pulsar «Actualizar»: descarga el .dmg, comprueba su huella SHA-256, copia la app nueva
/// junto a la instalada, la verifica y la cambia. Si la nueva no arranca, vuelve la anterior.
/// La app no tiene firma de Apple: la confianza es HTTPS + el repositorio de GitHub.
@MainActor
final class Updater: ObservableObject {
    static let shared = Updater()

    struct Release: Equatable { let version: String, url: URL, sha256: String, size: Int64 }
    enum Phase: Equatable {
        case idle, checking, upToDate, available, downloading, verifying, installing
        case failed(String)
    }

    @Published private(set) var phase: Phase = .idle
    @Published private(set) var release: Release?
    @Published private(set) var progress = 0.0
    @Published var auto = UserDefaults.standard.object(forKey: "updateCheck") as? Bool ?? true {
        didSet { UserDefaults.standard.set(auto, forKey: "updateCheck"); if auto { check() } }
    }

    private weak var model: AppModel?
    private var timer: Timer?
    /// Si la última actualización no arrancó y se volvió a esta versión, se explica en el aviso.
    private var rollback: String?

    static let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0"
    private static let repo = "https://github.com/juliotoribio/all_meetings_recorder/releases/download/"
    private static let asset = "AllMeetingsRecorder.dmg"
    private static var api: URL {
        #if DEBUG   // sólo en pruebas: la versión publicada siempre pregunta a GitHub
        if let u = ProcessInfo.processInfo.environment["RJT_UPDATE_API"].flatMap(URL.init) { return u }
        #endif
        return URL(string: "https://api.github.com/repos/juliotoribio/all_meetings_recorder/releases/latest")!
    }
    private static var dir: URL { SessionStore.home.appendingPathComponent("update") }

    /// La instalada con git se actualiza con git; sin permiso de escritura no se puede reemplazar.
    var supported: Bool {
        let app = Bundle.main.bundleURL
        return Worker.isBundled && app.pathExtension == "app"
            && !app.path.contains("/AppTranslocation/") && !app.path.hasPrefix("/Volumes/")
            && FileManager.default.isWritableFile(atPath: app.deletingLastPathComponent().path)
            && FileManager.default.isWritableFile(atPath: app.path)
    }

    var working: Bool { [.downloading, .verifying, .installing].contains(phase) }
    var showBanner: Bool { release != nil && phase != .checking }

    /// Motivo por el que ahora no se puede cerrar la app (nil = se puede).
    private var blocker: String? {
        if let r = model?.updateBlocker { return r }
        if SetupModel.shared.busy != nil { return "Se está instalando un componente." }
        if StorageSettings.shared.working { return "Se está liberando espacio." }
        if let id = Bundle.main.bundleIdentifier, NSRunningApplication.runningApplications(withBundleIdentifier: id).count > 1 {
            return "La app está abierta dos veces: cierra la otra copia."
        }
        // Otro proceso (terminal, agente) puede estar transcribiendo: el worker toma este candado.
        let fd = open(SessionStore.home.appendingPathComponent("worker.lock").path, O_RDWR)
        if fd >= 0 {
            defer { close(fd) }
            if flock(fd, LOCK_EX | LOCK_NB) != 0 { return "Hay una transcripción en curso." }
        }
        return nil
    }

    func attach(_ model: AppModel) {
        guard self.model == nil else { return }
        self.model = model
        // Avisa al instalador de que esta versión arrancó bien.
        if FileManager.default.fileExists(atPath: Self.dir.path) {
            try? Self.version.write(to: Self.dir.appendingPathComponent("launched"), atomically: true, encoding: .utf8)
        }
        let pending = Self.dir.appendingPathComponent("pending")
        if let v = try? String(contentsOf: pending, encoding: .utf8) {
            try? FileManager.default.removeItem(at: pending)
            if v != Self.version {
                rollback = "La versión \(v) no se pudo instalar. Sigues en la \(Self.version) y no se perdió nada."
                AppLog.write("actualización a \(v) no completada: se sigue en \(Self.version)")
            }
        }
        let env = ProcessInfo.processInfo.environment
        guard supported, env["RJT_SNAPSHOT"] == nil || env["RJT_UPDATE_API"] != nil else { return }
        if auto { check() }
        timer = Timer.scheduledTimer(withTimeInterval: 24 * 3600, repeats: true) { [weak self] _ in
            Task { @MainActor in if self?.auto == true { self?.check() } }
        }
    }

    // MARK: comprobar

    nonisolated static func numbers(_ v: String) -> [Int]? {
        let parts = v.split(separator: ".", omittingEmptySubsequences: false).map { Int($0) }
        return parts.contains(nil) || parts.isEmpty ? nil : parts.compactMap { $0 }
    }

    nonisolated static func newer(_ a: String, than b: String) -> Bool {
        guard let x = numbers(a), let y = numbers(b) else { return false }
        for i in 0..<max(x.count, y.count) {
            let l = i < x.count ? x[i] : 0, r = i < y.count ? y[i] : 0
            if l != r { return l > r }
        }
        return false
    }

    static func parse(_ data: Data) -> Release? {
        guard let o = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let tag = o["tag_name"] as? String, tag.hasPrefix("v"), numbers(String(tag.dropFirst())) != nil,
              let a = (o["assets"] as? [[String: Any]])?.first(where: { $0["name"] as? String == asset }),
              let link = a["browser_download_url"] as? String, let url = URL(string: link),
              let digest = a["digest"] as? String, digest.hasPrefix("sha256:"), digest.count == 71,
              let size = (a["size"] as? NSNumber)?.int64Value else { return nil }
        var allowed = link == repo + tag + "/" + asset
        #if DEBUG
        allowed = allowed || ProcessInfo.processInfo.environment["RJT_UPDATE_API"] != nil
        #endif
        guard allowed else { return nil }
        return Release(version: String(tag.dropFirst()), url: url, sha256: String(digest.dropFirst(7)), size: size)
    }

    func check(manual: Bool = false) {
        guard supported, !working, phase != .checking else { return }
        phase = .checking
        Task {
            do {
                var req = URLRequest(url: Self.api, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20)
                req.setValue("AllMeetingsRecorder", forHTTPHeaderField: "User-Agent")
                let cfg = URLSessionConfiguration.ephemeral
                let (data, resp) = try await URLSession(configuration: cfg).data(for: req)
                if let h = resp as? HTTPURLResponse, h.statusCode != 200 { throw UpdateError("GitHub respondió \(h.statusCode).") }
                guard let r = Self.parse(data) else { throw UpdateError("No se entendió la respuesta de GitHub.") }
                release = Self.newer(r.version, than: Self.version) ? r : nil
                phase = release == nil ? .upToDate : rollback.map { .failed($0) } ?? .available
                rollback = nil
            } catch {
                AppLog.write("actualización: no se pudo comprobar: \(error.localizedDescription)")
                // Sin internet no se molesta: el error sólo se ve si se pidió a mano.
                phase = manual ? .failed("No se pudo comprobar: \(error.localizedDescription)")
                               : (release == nil ? .idle : .available)
            }
            #if DEBUG
            if ProcessInfo.processInfo.environment["RJT_UPDATE_TEST"] != nil, phase == .available { install() }
            #endif
        }
    }

    // MARK: instalar

    func install() {
        guard let r = release, supported, !working else { return }
        if let b = blocker { phase = .failed(b + " Actualiza cuando termine."); return }
        progress = 0
        phase = .downloading
        AppLog.write("actualización: \(Self.version) → \(r.version)")
        Task {
            let fm = FileManager.default
            let app = Bundle.main.bundleURL
            let work = fm.temporaryDirectory.appendingPathComponent("amr-update-\(UUID().uuidString)")
            // Al lado de la app: mismo disco, así el cambio es un simple renombrado.
            let stage = app.deletingLastPathComponent().appendingPathComponent(".amr-update-\(UUID().uuidString)")
            do {
                try fm.createDirectory(at: work, withIntermediateDirectories: true)
                try fm.createDirectory(at: stage, withIntermediateDirectories: false)
                let dmg = work.appendingPathComponent(Self.asset)
                try await Self.download(r.url, to: dmg) { p in Task { @MainActor in self.progress = p } }
                phase = .verifying
                let new = stage.appendingPathComponent(app.lastPathComponent)
                let id = Bundle.main.bundleIdentifier ?? ""
                try await Task.detached { try Self.prepare(dmg, r, work: work, new: new, bundleID: id) }.value
                try? fm.removeItem(at: work)
                // Desde aquí hasta cerrar no hay esperas: nada puede empezar a grabar en medio.
                if let b = blocker { throw UpdateError(b + " Actualiza cuando termine.") }
                phase = .installing
                try swap(app: app, new: new, stage: stage, version: r.version)
            } catch {
                try? fm.removeItem(at: work)
                try? fm.removeItem(at: stage)
                AppLog.write("actualización fallida: \(error.localizedDescription)")
                phase = .failed(error.localizedDescription)
            }
        }
    }

    private nonisolated static func download(_ url: URL, to dest: URL, progress: @escaping @Sendable (Double) -> Void) async throws {
        let session = URLSession(configuration: .ephemeral)
        defer { session.finishTasksAndInvalidate() }
        var obs: NSKeyValueObservation?
        try await withCheckedThrowingContinuation { (c: CheckedContinuation<Void, Error>) in
            let t = session.downloadTask(with: url) { tmp, resp, err in
                do {
                    if let err { throw err }
                    if let h = resp as? HTTPURLResponse, h.statusCode != 200 { throw UpdateError("La descarga falló (\(h.statusCode)).") }
                    guard let tmp else { throw UpdateError("La descarga falló.") }
                    try FileManager.default.moveItem(at: tmp, to: dest)
                    c.resume()
                } catch { c.resume(throwing: error) }
            }
            obs = t.progress.observe(\.fractionCompleted) { p, _ in progress(p.fractionCompleted) }
            t.resume()
        }
        obs?.invalidate()
    }

    nonisolated static func sha256(_ file: URL) throws -> String {
        let h = try FileHandle(forReadingFrom: file)
        defer { try? h.close() }
        var sha = SHA256()
        while let d = try h.read(upToCount: 4 << 20), !d.isEmpty { sha.update(data: d) }
        return sha.finalize().map { String(format: "%02x", $0) }.joined()
    }

    private nonisolated static func prepare(_ dmg: URL, _ r: Release, work: URL, new: URL, bundleID: String) throws {
        let size = (try FileManager.default.attributesOfItem(atPath: dmg.path)[.size] as? NSNumber)?.int64Value
        guard size == r.size, try sha256(dmg) == r.sha256.lowercased() else {
            throw UpdateError("La descarga no coincide con la publicada. No se cambió nada.")
        }
        let mount = work.appendingPathComponent("dmg")
        try run("/usr/bin/hdiutil", ["attach", dmg.path, "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount.path])
        defer { _ = try? run("/usr/bin/hdiutil", ["detach", mount.path, "-force"]) }
        let src = mount.appendingPathComponent("All Meetings Recorder.app")
        try run("/usr/bin/ditto", [src.path, new.path])
        // Info.plist leído del disco (Bundle guarda copias en memoria).
        let data = try Data(contentsOf: new.appendingPathComponent("Contents/Info.plist"))
        let info = try PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any] ?? [:]
        guard info["CFBundleIdentifier"] as? String == bundleID,
              info["CFBundleShortVersionString"] as? String == r.version else {
            throw UpdateError("El contenido de la descarga no es la versión esperada. No se cambió nada.")
        }
        if let min = info["LSMinimumSystemVersion"] as? String {
            let v = ProcessInfo.processInfo.operatingSystemVersion
            if newer(min, than: "\(v.majorVersion).\(v.minorVersion).\(v.patchVersion)") {
                throw UpdateError("La versión \(r.version) necesita macOS \(min).")
            }
        }
        try run("/usr/bin/codesign", ["--verify", "--deep", "--strict", new.path])
        try run(new.appendingPathComponent("Contents/Resources/worker/bin/recorder").path, ["--help"])
    }

    @discardableResult
    private nonisolated static func run(_ path: String, _ args: [String]) throws -> Int32 {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: path)
        p.arguments = args
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try p.run()
        p.waitUntilExit()
        guard p.terminationStatus == 0 else {
            throw UpdateError("Falló la comprobación (\((path as NSString).lastPathComponent)). No se cambió nada.")
        }
        return 0
    }

    /// Un script aparte espera a que la app se cierre, la cambia y la reabre.
    private func swap(app: URL, new: URL, stage: URL, version: String) throws {
        let fm = FileManager.default
        try fm.createDirectory(at: Self.dir, withIntermediateDirectories: true)
        try version.write(to: Self.dir.appendingPathComponent("pending"), atomically: true, encoding: .utf8)
        let script = Self.dir.appendingPathComponent("install.sh")
        try Self.script.write(to: script, atomically: true, encoding: .utf8)
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = [script.path, String(ProcessInfo.processInfo.processIdentifier), app.path, new.path, stage.path,
                       version, Self.dir.appendingPathComponent("launched").path]
            + ProcessInfo.processInfo.environment.filter { $0.key.hasPrefix("RJT_") }.map { "\($0.key)=\($0.value)" }
        let log = Self.dir.appendingPathComponent("install.log")
        fm.createFile(atPath: log.path, contents: nil)
        let out = try FileHandle(forWritingTo: log)
        p.standardOutput = out
        p.standardError = out
        p.standardInput = FileHandle.nullDevice
        try p.run()
        // Una hoja abierta (Configuración) impediría cerrar la app.
        for w in NSApp.windows { if let s = w.attachedSheet { w.endSheet(s) } }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { NSApp.terminate(nil) }
        // Si macOS no la cerró: aquí no hay nada grabándose (el estado «installing» lo impide).
        DispatchQueue.main.asyncAfter(deadline: .now() + 6) { exit(0) }
    }

    /// $1 pid · $2 app · $3 nueva · $4 carpeta temporal · $5 versión · $6 marca de arranque · resto: RJT_*
    private nonisolated static let script = #"""
    #!/bin/sh
    PID=$1; APP=$2; NEW=$3; STAGE=$4; VERSION=$5; MARK=$6; shift 6
    OLD="$STAGE/anterior.app"
    launch() {
      n=$#; while [ "$n" -gt 0 ]; do v=$1; shift; set -- "$@" --env "$v"; n=$((n-1)); done
      /usr/bin/open -n "$APP" "$@"
    }
    i=0
    while kill -0 "$PID" 2>/dev/null; do
      i=$((i+1)); [ "$i" -gt 120 ] && { echo "la app no se cerró: no se cambia nada"; rm -rf "$STAGE"; exit 1; }
      sleep 0.5
    done
    rm -f "$MARK"
    mv "$APP" "$OLD" || { echo "no se pudo apartar la anterior"; rm -rf "$STAGE"; launch "$@"; exit 1; }
    if ! mv "$NEW" "$APP"; then
      echo "no se pudo poner la nueva: vuelve la anterior"
      mv "$OLD" "$APP" && rm -rf "$STAGE"; launch "$@"; exit 1
    fi
    launch "$@"
    i=0
    while [ "$i" -lt 90 ]; do
      [ "$(cat "$MARK" 2>/dev/null)" = "$VERSION" ] && { echo "instalada $VERSION"; rm -rf "$STAGE"; exit 0; }
      i=$((i+1)); sleep 0.5
    done
    echo "la nueva no arrancó: vuelve la anterior"
    /usr/bin/pkill -f "^$APP/Contents/MacOS/"
    sleep 1
    mv "$APP" "$STAGE/fallida.app" && mv "$OLD" "$APP" && rm -rf "$STAGE"
    launch "$@"
    exit 1
    """#
}

struct UpdateError: LocalizedError {
    let errorDescription: String?
    init(_ s: String) { errorDescription = s }
}

// MARK: - vista

/// Franja bajo la cabecera cuando hay una versión nueva.
struct UpdateBanner: View {
    @ObservedObject var up = Updater.shared
    @ObservedObject var model: AppModel

    var body: some View {
        if up.showBanner, let r = up.release {
            HStack(spacing: 12) {
                Image(systemName: "arrow.down.circle.fill").foregroundStyle(T.accent)
                Text(text(r)).font(.system(size: 13)).foregroundStyle(T.text).lineLimit(2)
                Spacer(minLength: 8)
                if up.working {
                    ProgressView().controlSize(.small)
                } else {
                    Button { up.install() } label: {
                        Text("Actualizar").font(.system(size: 12.5, weight: .medium)).foregroundStyle(T.ink)
                            .padding(.horizontal, 14).frame(height: 28)
                            .background(T.accent, in: Capsule()).contentShape(Capsule())
                    }
                    .buttonStyle(.plain)
                    .disabled(model.isRecording).opacity(model.isRecording ? 0.4 : 1)
                }
            }
            .padding(.horizontal, 20).padding(.vertical, 8)
            .background(T.panel)
            Rectangle().fill(T.line).frame(height: 1)
        }
    }

    private func text(_ r: Updater.Release) -> String {
        switch up.phase {
        case .downloading: "Descargando la versión \(r.version)… \(Int(up.progress * 100)) %"
        case .verifying: "Comprobando la descarga…"
        case .installing: "Instalando. La app se reabrirá sola…"
        case .failed(let e): e
        default: model.isRecording ? "Versión \(r.version) disponible. Podrás actualizar al terminar de grabar."
                                   : "Versión \(r.version) disponible (tienes la \(Updater.version))."
        }
    }
}

struct UpdateSettingsGroup: View {
    @ObservedObject var up = Updater.shared

    var body: some View {
        SettingsGroup(title: "Actualizaciones",
                      footer: "Solo se pregunta a GitHub cuál es la última versión; no se envía nada de tus reuniones. Tras actualizar, macOS puede volver a pedir permisos de micrófono y audio.") {
            SettingsRow(title: "Versión \(Updater.version)", detail: status) {
                if up.working || up.phase == .checking {
                    ProgressView().controlSize(.small)
                } else if up.release != nil {
                    PillButton(title: "Actualizar", height: 28) { up.install() }
                } else if up.supported {
                    PillButton(title: "Buscar ahora", height: 28) { up.check(manual: true) }
                }
            }
            if up.supported {
                SettingsRow(title: "Avisar de versiones nuevas", detail: "Al abrir la app y una vez al día.") {
                    Toggle("", isOn: $up.auto).labelsHidden().toggleStyle(.switch).tint(T.accent)
                }
            }
        }
    }

    private var status: String {
        if !up.supported {
            return Worker.isBundled ? "Para poder actualizarla, la app debe estar en Aplicaciones."
                                    : "Instalada desde el código: se actualiza con git pull y ./install.sh."
        }
        switch up.phase {
        case .idle: return "Aún no se ha comprobado."
        case .checking: return "Comprobando…"
        case .upToDate: return "Tienes la última versión."
        case .available: return "Hay una versión nueva: \(up.release?.version ?? "")."
        case .downloading: return "Descargando… \(Int(up.progress * 100)) %"
        case .verifying: return "Comprobando la descarga…"
        case .installing: return "Instalando…"
        case .failed(let e): return e
        }
    }
}
