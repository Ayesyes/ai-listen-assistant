import AppKit
import ApplicationServices

/// 轮询只取角色和选区位置。读取文字必须源于用户点击、系统服务或快捷键。
enum SelectionAccess {
    static let hint = "未取到选中文字。可用右键「服务 → 听所选重点」，或复制后点耳机菜单「听剪贴板重点」。"
    static let minimum = 4
    static let maximum = 20_000

    static func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else { return nil }
        return value
    }

    static func asElement(_ value: CFTypeRef?) -> AXUIElement? {
        guard let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
        return (value as! AXUIElement)
    }

    static func permitted(_ element: AXUIElement, pid: pid_t) -> Bool {
        var actual: pid_t = 0
        guard AXUIElementGetPid(element, &actual) == .success, actual == pid,
              actual != ProcessInfo.processInfo.processIdentifier else { return false }
        return !isProtected(role: attribute(element, kAXRoleAttribute) as? String,
                            subrole: attribute(element, kAXSubroleAttribute) as? String,
                            protected: attribute(element, "AXProtectedContent") as? Bool == true)
    }

    static func isProtected(role: String?, subrole: String?, protected: Bool) -> Bool {
        protected || role == "AXSecureTextField" || subrole == "AXSecureTextField"
    }

    static func valid(_ raw: String?) -> String? {
        guard let clean = raw?.trimmingCharacters(in: .whitespacesAndNewlines),
              clean.count >= minimum else { return nil }
        return clean
    }

    static func range(_ element: AXUIElement) -> CFRange? {
        guard let raw = attribute(element, kAXSelectedTextRangeAttribute),
              CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
        let value = raw as! AXValue
        var result = CFRange()
        guard AXValueGetType(value) == .cfRange, AXValueGetValue(value, .cfRange, &result),
              result.location >= 0, result.length > 0 else { return nil }
        return result
    }

    static func atRange(_ element: AXUIElement, range: CFRange) -> String? {
        var r = range
        guard r.location >= 0, r.length > 0, r.length <= 100_000,
              let value = AXValueCreate(.cfRange, &r) else { return nil }
        for name in [kAXStringForRangeParameterizedAttribute, kAXAttributedStringForRangeParameterizedAttribute] {
            var raw: CFTypeRef?
            if AXUIElementCopyParameterizedAttributeValue(element, name as CFString, value, &raw) == .success,
               let text = (raw as? String) ?? (raw as? NSAttributedString)?.string,
               text.utf16.count == r.length { return text }
        }
        return nil
    }

    /// 某些终端只提供选中文本，不提供位置。没有范围时只允许直接请求选区，
    /// 绝不使用整个文稿、模拟复制或回退到之前的剪贴板内容。
    static func read(_ element: AXUIElement, pid: pid_t, expected: CFRange?) -> String? {
        guard permitted(element, pid: pid), sameRange(range(element), expected) else { return nil }
        let direct = attribute(element, kAXSelectedTextAttribute) as? String
        let text = direct.flatMap { $0.isEmpty ? nil : $0 } ?? expected.flatMap { atRange(element, range: $0) }
        guard let text = valid(text),
              NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
              let current = focused(pid: pid), CFEqual(current, element),
              sameRange(range(current), expected) else { return nil }
        return text
    }

    static func sameRange(_ lhs: CFRange?, _ rhs: CFRange?) -> Bool {
        lhs?.location == rhs?.location && lhs?.length == rhs?.length
    }

    static func focused(pid: pid_t) -> AXUIElement? {
        let system = AXUIElementCreateSystemWide()
        guard let element = asElement(attribute(system, kAXFocusedUIElementAttribute)),
              permitted(element, pid: pid) else { return nil }
        return element
    }

#if !AI_READER_PUBLIC_PREVIEW
    static func listenNow() {
        guard AXIsProcessTrusted(),
              let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier,
              let element = focused(pid: pid),
              let text = read(element, pid: pid, expected: range(element)) else {
            PlaybackStatusCenter.shared.showFailure(hint, allowRetry: false)
            return
        }
        SelectionTrigger.handle(text: text, mode: "highlights_selection", source: "shortcut")
    }

    /// 只信明确标注为助手消息的单一容器，不把网页、终端缓冲区或文档当回复。
    static func isReply(role: String, tags: [String]) -> Bool {
        guard ["AXGroup", "AXArticle", "AXListItem", "AXStaticText"].contains(role) else { return false }
        let labels = Set(tags.map { $0.lowercased().replacingOccurrences(of: "_", with: "-") })
        let positives: Set<String> = ["assistant-message", "assistant-response", "ai-response",
            "assistant message", "assistant response", "ai response", "助手回复", "助手消息", "ai 回复"]
        let conflicts: Set<String> = ["user-message", "user message", "用户消息", "conversation", "chat-log"]
        return !labels.isDisjoint(with: positives) && labels.isDisjoint(with: conflicts)
    }

    private static func marked(_ node: AXUIElement, role: String) -> Bool {
        let tags = [kAXSubroleAttribute, kAXRoleDescriptionAttribute, kAXIdentifierAttribute]
            .compactMap { attribute(node, $0) as? String }
            + (attribute(node, "AXDOMClassList") as? [String] ?? [])
        return isReply(role: role, tags: tags)
    }

    static func boundary(_ element: AXUIElement, pid: pid_t) -> AXUIElement? {
        var next: AXUIElement? = element
        for _ in 0..<6 {
            guard let node = next, permitted(node, pid: pid),
                  let role = attribute(node, kAXRoleAttribute) as? String,
                  ["AXGroup","AXListItem","AXStaticText","AXArticle","AXLink","AXHeading"].contains(role)
            else { break }
            if marked(node, role: role) { return node }
            next = asElement(attribute(node, kAXParentAttribute))
        }
        return nil
    }

    static func includesSelection(_ text: String, _ selection: String) -> Bool {
        let body = text.filter { !$0.isWhitespace }
        let part = selection.filter { !$0.isWhitespace }
        return text.count <= maximum && part.count >= minimum && body.count > part.count
            && body.components(separatedBy: part).count == 2
    }

    /// 仅点击预览后遍历静态文本。发现嵌套回复、编辑区或未知子树就放弃扩展。
    static func preview(_ root: AXUIElement, pid: pid_t, selection: String) -> String? {
        var blocks = [String]()
        var remaining = 120
        var size = 0
        let deadline = ProcessInfo.processInfo.systemUptime + 1.2
        func collect(_ node: AXUIElement, depth: Int) -> Bool {
            remaining -= 1
            guard depth <= 10, remaining >= 0, ProcessInfo.processInfo.systemUptime <= deadline,
                  permitted(node, pid: pid),
                  let role = attribute(node, kAXRoleAttribute) as? String else { return false }
            if depth > 0 && marked(node, role: role) { return false }
            if ["AXButton","AXMenuButton","AXToolbar"].contains(role) { return true }
            if role == "AXStaticText" {
                guard let text = attribute(node, kAXValueAttribute) as? String else { return false }
                size += text.count
                if size > maximum { return false }
                blocks.append(text)
                return true
            }
            guard ["AXGroup","AXArticle","AXList","AXListItem","AXLink","AXHeading"].contains(role),
                  let children = attribute(node, kAXChildrenAttribute) as? [AXUIElement],
                  !children.isEmpty, children.count <= remaining else { return false }
            return children.allSatisfy { collect($0, depth: depth + 1) }
        }
        guard collect(root, depth: 0) else { return nil }
        let body = blocks.joined(separator: "\n")
        return includesSelection(body, selection) ? body : nil
    }

    static func approve(_ body: String) -> Bool {
        let alert = NSAlert()
        alert.messageText = "听这条回复的重点？"
        alert.informativeText = "共 \(body.count) 个字符。请确认只包含你要听的回复。确认后，这段文字会保存到本机并用于生成云端 AI 听稿。"
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 440, height: 230))
        scroll.hasVerticalScroller = true
        let view = NSTextView(frame: scroll.contentView.bounds)
        view.isEditable = false
        view.isVerticallyResizable = true
        view.autoresizingMask = [.width]
        view.textContainer?.widthTracksTextView = true
        view.font = .systemFont(ofSize: 14)
        view.string = body
        scroll.documentView = view
        alert.accessoryView = scroll
        alert.addButton(withTitle: "取消").keyEquivalent = "\r"
        alert.addButton(withTitle: "确认听重点").keyEquivalent = ""
        NSApp.activate(ignoringOtherApps: true)
        return alert.runModal() == .alertSecondButtonReturn
    }
#endif
}
