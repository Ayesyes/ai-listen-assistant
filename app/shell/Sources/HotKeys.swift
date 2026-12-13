import AppKit
import Carbon.HIToolbox

// MARK: - 全局热键（T2a：选中 → ⌘C → 热键朗读剪贴板）
// ⌥⌘L   从选中处读到结尾（S1，仅开发构建）
// ⌥⌘⇧L  只读所选（S2）
// ⌥⌘.   停止播放
final class HotKeys {
    private var refs: [EventHotKeyRef?] = []
    private var handlerRef: EventHandlerRef?

#if !AI_READER_PUBLIC_PREVIEW
    static let idReadToEnd: UInt32 = 1
    static let idListenNow: UInt32 = 4
#endif
    static let idReadSelection: UInt32 = 2
    static let idStop: UInt32 = 3

    func registerAll() -> [String: Bool] {
        var results: [String: Bool] = [:]

        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard),
                                 eventKind: UInt32(kEventHotKeyPressed))
        let userData = Unmanaged.passUnretained(self).toOpaque()
        let status = InstallEventHandler(GetApplicationEventTarget(),
                                         hotKeyCallback, 1, &spec, userData,
                                         &handlerRef)
        guard status == noErr else {
            ShellLog.write("hotkey handler install failed: \(status)")
            return ["handler": false]
        }

        let playbackCombos: [(UInt32, UInt32, UInt32, String)] = [
            (UInt32(kVK_ANSI_L), UInt32(cmdKey | optionKey | shiftKey),
             HotKeys.idReadSelection, "readSelection"),
            (UInt32(kVK_ANSI_Period), UInt32(cmdKey | optionKey),
             HotKeys.idStop, "stop"),
        ]
#if AI_READER_PUBLIC_PREVIEW
        let combos = playbackCombos
#else
        let combos = [(UInt32(kVK_ANSI_L), UInt32(cmdKey | optionKey | controlKey),
                       HotKeys.idListenNow, "listenNow"),
                      (UInt32(kVK_ANSI_L), UInt32(cmdKey | optionKey),
                       HotKeys.idReadToEnd, "readToEnd")] + playbackCombos
#endif
        for (keyCode, modifiers, id, name) in combos {
            var ref: EventHotKeyRef?
            let hotKeyID = EventHotKeyID(signature: OSType(0x41495248), id: id)
            let rc = RegisterEventHotKey(keyCode, modifiers, hotKeyID,
                                         GetApplicationEventTarget(), 0, &ref)
            results[name] = (rc == noErr)
            if rc != noErr { ShellLog.write("hotkey \(name) register failed: \(rc)") }
            refs.append(ref)
        }
        ShellLog.write("hotkeys registered: \(results)")
        return results
    }
}

private let hotKeyCallback: EventHandlerUPP = { _, event, userData -> OSStatus in
    guard let event = event, let userData = userData else { return noErr }
    var hotKeyID = EventHotKeyID()
    GetEventParameter(event, EventParamName(kEventParamDirectObject),
                      EventParamType(typeEventHotKeyID), nil,
                      MemoryLayout<EventHotKeyID>.size, nil, &hotKeyID)
    _ = Unmanaged<HotKeys>.fromOpaque(userData).takeUnretainedValue()
    switch hotKeyID.id {
#if !AI_READER_PUBLIC_PREVIEW
    case HotKeys.idListenNow:
        SelectionAccess.listenNow()
    case HotKeys.idReadToEnd:
        let pasteboard = NSPasteboard.general.string(forType: .string) ?? ""
        SelectionTrigger.handle(text: pasteboard, mode: "to_end", source: "hotkey")
#endif
    case HotKeys.idReadSelection:
        let pasteboard = NSPasteboard.general.string(forType: .string) ?? ""
        SelectionTrigger.handle(text: pasteboard, mode: "selection", source: "hotkey")
    case HotKeys.idStop:
        SelectionTrigger.stopPlayback()
    default:
        break
    }
    return noErr
}
