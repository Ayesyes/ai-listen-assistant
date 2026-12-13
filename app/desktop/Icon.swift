// Generate an original macOS icon at native resolutions at build time.
import AppKit
let target = URL(fileURLWithPath:CommandLine.arguments[1])
try FileManager.default.createDirectory(at:target, withIntermediateDirectories:true)
for points in [16,32,128,256,512] {
    for scale in [1,2] {
        let side = points * scale
        let rep = NSBitmapImageRep(bitmapDataPlanes:nil,pixelsWide:side,pixelsHigh:side,
              bitsPerSample:8,samplesPerPixel:4,hasAlpha:true,isPlanar:false,
              colorSpaceName:.deviceRGB,bytesPerRow:0,bitsPerPixel:0)!
        let ctx = NSGraphicsContext(bitmapImageRep:rep)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = ctx
        ctx.cgContext.scaleBy(x:CGFloat(side)/1024,y:CGFloat(side)/1024)
        let bg = NSBezierPath(roundedRect:NSRect(x:82,y:82,width:860,height:860),
                              xRadius:203,yRadius:203)
        let shadow = NSShadow()
        shadow.shadowBlurRadius = 23
        shadow.shadowOffset = NSSize(width:0,height:-13)
        shadow.shadowColor = NSColor.black.withAlphaComponent(0.28)
        NSGraphicsContext.saveGraphicsState()
        shadow.set()
        NSColor(red:0.04,green:0.12,blue:0.32,alpha:1).setFill()
        bg.fill()
        NSGraphicsContext.restoreGraphicsState()
        NSGradient(starting:NSColor(red:0.13,green:0.48,blue:0.96,alpha:1),
                   ending:NSColor(red:0.10,green:0.10,blue:0.45,alpha:1))!.draw(in:bg,angle:245)
        let arc = NSBezierPath()
        arc.move(to: NSPoint(x:238,y:406))
        arc.line(to:NSPoint(x:238,y:505))
        arc.curve(to:NSPoint(x:786,y:505),controlPoint1:NSPoint(x:238,y:867),
                  controlPoint2:NSPoint(x:786,y:867))
        arc.line(to:NSPoint(x:786,y:406))
        arc.lineWidth = 65
        NSColor.white.setStroke()
        arc.stroke()
        NSColor.white.setFill()
        for x in [205,693] {
            NSBezierPath(roundedRect:NSRect(x:x,y:277,width:126,height:215),
                         xRadius:55,yRadius:55).fill()
        }
        NSColor(red:0.34,green:1,blue:0.88,alpha:1).setFill()
        for (i,h) in [104,255,155].enumerated() {
            NSBezierPath(roundedRect:NSRect(x:405+i*81,y:458-h/2,width:52,height:h),
                         xRadius:26,yRadius:26).fill()
        }
        NSGraphicsContext.restoreGraphicsState()
        let name="icon_\(points)x\(points)" + (scale==2 ? "@2x":"") + ".png"
        try rep.representation(using:.png,properties:[:])!.write(to:target.appendingPathComponent(name))
    }
}
