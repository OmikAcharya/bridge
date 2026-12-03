ObjC.import('AppKit');
ObjC.import('Foundation');

function run() {
    const input = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    const { text, script } = JSON.parse(ObjC.unwrap(
        $.NSString.alloc.initWithDataEncoding(input, $.NSUTF8StringEncoding)
    ));
    const board = $.NSPasteboard.generalPasteboard;
    const originalCount = board.changeCount;
    const items = board.pasteboardItems;
    const saved = $.NSMutableArray.alloc.init;
    for (let i = 0; i < items.count; i++) {
        const item = items.objectAtIndex(i);
        const copy = $.NSPasteboardItem.alloc.init;
        const types = item.types;
        for (let j = 0; j < types.count; j++) {
            const type = types.objectAtIndex(j);
            const data = item.dataForType(type);
            if (data.isNil() || !copy.setDataForType(data, type)) {
                throw new Error('Could not preserve the clipboard');
            }
        }
        saved.addObject(copy);
    }
    const prompt = $.NSPasteboardItem.alloc.init;
    if (!prompt.setStringForType($(text), $.NSPasteboardTypeString)) {
        throw new Error('Could not prepare the clipboard');
    }
    if (originalCount !== board.changeCount) {
        throw new Error('The clipboard changed before delivery');
    }

    let ownedCount = board.clearContents;
    try {
        if (!board.writeObjects($.NSArray.arrayWithObject(prompt))) {
            throw new Error('Could not write to the clipboard');
        }
        ownedCount = board.changeCount;
        const task = $.NSTask.alloc.init;
        const output = $.NSPipe.pipe;
        task.launchPath = '/usr/bin/osascript';
        task.arguments = ['-e', `with timeout of 3 seconds
${script}
end timeout`];
        task.standardOutput = output;
        task.standardError = output;
        if (board.changeCount !== ownedCount) {
            throw new Error('The clipboard changed before delivery');
        }
        task.launch;
        const deadline = Date.now() + 5000;
        while (task.running && Date.now() < deadline) {
            $.NSThread.sleepForTimeInterval(0.025);
        }
        if (task.running) {
            task.terminate;
            throw new Error('Clipboard automation timed out. Check the destination before resending.');
        }
        const data = output.fileHandleForReading.readDataToEndOfFile;
        const message = ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding));
        $.NSThread.sleepForTimeInterval(0.25);
        if (task.terminationStatus !== 0) {
            throw new Error(message.trim() || 'Clipboard automation failed');
        }
        return message.trim();
    } finally {
        if (board.changeCount === ownedCount) {
            board.clearContents;
            if (saved.count && !board.writeObjects(saved)) {
                throw new Error('Could not restore the clipboard after delivery');
            }
        }
    }
}
