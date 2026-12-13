import AppKit

// MARK: - 系统服务（T1：任意应用选中文字 → 右键 → 服务 → 用听读助手朗读）
// Info.plist 的 NSServices 消息名与此处 @objc 方法名一致。
final class ServiceProvider: NSObject {
#if !AI_READER_PUBLIC_PREVIEW
    @objc func listenHighlightsService(_ pboard: NSPasteboard, userData: String?,
                                       error: AutoreleasingUnsafeMutablePointer<NSString?>) {
        guard let text = SelectionAccess.valid(pboard.string(forType: .string)) else {
            error.pointee = "请选中至少 4 个字符" as NSString
            return
        }
        SelectionTrigger.handle(text: text, mode: "highlights_selection", source: "service")
    }

    /// S1：从选中处读到本条回复结尾
    @objc func readToEndService(_ pboard: NSPasteboard, userData: String?,
                                error: AutoreleasingUnsafeMutablePointer<NSString?>) {
        guard let text = pboard.string(forType: .string), !text.isEmpty else {
            error.pointee = "没有可朗读的文字" as NSString
            return
        }
        SelectionTrigger.handle(text: text, mode: "to_end", source: "service")
    }
#endif

    /// S2：只读选中文字
    @objc func readSelectionService(_ pboard: NSPasteboard, userData: String?,
                                    error: AutoreleasingUnsafeMutablePointer<NSString?>) {
        guard let text = pboard.string(forType: .string), !text.isEmpty else {
            error.pointee = "没有可朗读的文字" as NSString
            return
        }
        SelectionTrigger.handle(text: text, mode: "selection", source: "service")
    }

    static func install() -> ServiceProvider {
        let provider = ServiceProvider()
        NSApp.servicesProvider = provider
        NSUpdateDynamicServices()
        ShellLog.write("services provider installed")
        return provider
    }
}
