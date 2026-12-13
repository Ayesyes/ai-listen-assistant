#if AI_READER_DESKTOP
import AppKit

/// A new Mac has no menu or local service until installation succeeds.
final class SetupWindow: NSObject, NSWindowDelegate {
    private let setup: DesktopSetup
    private let finish: () -> Void
    private let window = NSWindow(contentRect: NSRect(x:0,y:0,width:520,height:364),
                                  styleMask: [.titled,.closable,.miniaturizable], backing:.buffered, defer:false)
    private let title = NSTextField(labelWithString: "在这台 Mac 上准备听读")
    private let details = NSTextField(wrappingLabelWithString: "")
    private let progress = NSProgressIndicator()
    private let next = NSButton(title: "下载并安装", target:nil, action:nil)
    private let leave = NSButton(title: "稍后再说", target:nil, action:nil)
    private var job: DesktopSetup?
    private var complete = false

    init(_ setup: DesktopSetup, finish: @escaping () -> Void) {
        self.setup = setup
        self.finish = finish
        super.init()
        window.title = "AI 听读助手"
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.titlebarAppearsTransparent = true
        let root = window.contentView!
        let icon = NSImageView(frame:NSRect(x:28,y:283,width:54,height:54))
        icon.image = NSApp.applicationIconImage
        title.frame = NSRect(x:96,y:292,width:404,height:33)
        title.font = .systemFont(ofSize:21,weight:.semibold)
        details.frame = NSRect(x:34,y:180,width:452,height:86)
        details.font = .systemFont(ofSize:14)
        details.stringValue = "将从 Astral、PyPI 和 Hugging Face 下载约 2.14 GB 的预编译组件和语音模型。请留出至少 4 GB 空间。已有模型通过校验后会直接使用。"
        progress.frame = NSRect(x:34,y:181,width:452,height:12)
        progress.isIndeterminate = false
        progress.isHidden = true
        progress.maxValue = 1
        let info = NSTextField(wrappingLabelWithString:
            "朗读原文在本机完成，无需密钥。AI 听重点默认关闭，需用你自己的 DeepSeek 等服务商 API Key 开启，费用由服务商向你的账号收取。")
        info.frame = NSRect(x:34,y:76,width:452,height:78)
        info.font = .systemFont(ofSize:13)
        info.textColor = .secondaryLabelColor
        next.frame = NSRect(x:328,y:21,width:166,height:36)
        leave.frame = NSRect(x:191,y:21,width:134,height:36)
        next.bezelStyle = .rounded
        leave.bezelStyle = .rounded
        next.keyEquivalent = "\r"
        leave.keyEquivalent = "\u{1b}"
        next.target = self; next.action = #selector(begin)
        leave.target = self; leave.action = #selector(stop)
        for element: NSView in [icon,title,details,progress,info,next,leave] { root.addSubview(element) }
        window.center()
    }

    func show() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps:true)
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool { stop(); return false }
    @objc private func stop() {
        if let task = job {
            task.cancel()
            leave.isEnabled = false
            details.stringValue = "正在保存下载进度…"
        } else {
            NSApp.terminate(nil)
        }
    }
    @objc private func begin() {
        guard job == nil else { return }
        if complete {
            window.orderOut(nil)
            finish()
            return
        }
        next.isEnabled = false
        next.title = "安装中…"
        leave.title = "暂停并退出"
        title.stringValue = "检查本机文件"
        details.stringValue = "正在准备文件夹…"
        progress.doubleValue = 0
        progress.isHidden = false
        let task = DesktopSetup(setup.assets, base:setup.base) { [weak self] heading, message, fraction in
            DispatchQueue.main.async { [weak self] in
                guard let self, self.leave.isEnabled, self.job != nil else { return }
                self.title.stringValue = heading
                self.details.stringValue = message
                self.progress.doubleValue = fraction
            }
        }
        job = task
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result { try task.prepare() }
            DispatchQueue.main.async { [weak self] in self?.didFinish(result) }
        }
    }
    private func didFinish(_ result: Result<Void,Error>) {
        job = nil
        guard leave.isEnabled else { NSApp.terminate(nil); return }
        next.isEnabled = true
        switch result {
        case .success:
            complete = true
            title.stringValue = "准备好了"
            details.stringValue = "进入完整面板后，粘贴文字，点「朗读原文 · 本机」。想听 AI 摘要，可在「AI 听稿设置」里选择服务商、填写密钥。以后随时从菜单栏的耳机图标打开。"
            progress.doubleValue = 1
            leave.title = "退出"
            next.title = "开始使用"
        case .failure(let error):
            title.stringValue = "安装未完成"
            progress.isHidden = true
            details.stringValue = error.localizedDescription
            next.title = "重试"
            leave.title = "退出"
        }
    }
}
#endif
