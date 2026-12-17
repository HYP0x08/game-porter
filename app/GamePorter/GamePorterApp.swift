import SwiftUI

@main
enum Main {
    @MainActor static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        if args.first == "--headless" { Headless.run(Array(args.dropFirst())) }
        GamePorterApp.main()
    }
}

struct GamePorterApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @StateObject private var model = ConversionModel()

    var body: some Scene {
        Window("Game Porter", id: "main") {
            ContentView(model: model)
        }
        .defaultSize(width: 620, height: 660)  // room for what the game needs
        .commands { CommandGroup(replacing: .newItem) {} }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}
