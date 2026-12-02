// Exercise editor registrations, asynchronous revisions, includes and process cleanup.
const assert = require("node:assert/strict");
const path = require("node:path");
const { registerLanguageFeatures, LanguageWorker } = require(process.argv[2]);
const pause = () => new Promise(resolve => setTimeout(resolve, 180));

class Range {
    constructor(a, b, c, d) { this.start = { line: a, character: b }; this.end = { line: c, character: d }; }
    intersection() { return this; }
}
const uri = filename => ({ fsPath: path.resolve(filename), scheme: "file", toString() { return this.fsPath; } });
function document(filename, text) {
    return { uri: uri(filename), languageId: "ooc", version: 1, text,
        getText(range) {
            if (!range) return this.text;
            return this.text.split("\n")[range.start.line].slice(range.start.character, range.end.character);
        } };
}

async function main() {
    const callbacks = {}, providers = {}, collection = new Map(), workers = [], jobs = [];
    const disposable = () => ({ dispose() {} });
    const event = name => callback => { callbacks[name] = callback; return disposable(); };
    const root = document("editor-main.ckt", "bad");
    const include = document("editor-include.ckt", "unsaved include");
    const workspace = {
        isTrusted: true, textDocuments: [root, include],
        getConfiguration: () => ({ get: (name, fallback) => name === "diagnosticsDelay" ? 150 : fallback }),
        onDidOpenTextDocument: event("open"), onDidChangeTextDocument: event("change"),
        onDidSaveTextDocument: event("save"), onDidCloseTextDocument: event("close"),
        onDidGrantWorkspaceTrust: event("trust"), onDidChangeConfiguration: event("configuration"),
        createFileSystemWatcher: () => ({ dispose() {}, onDidChange: event("disk"),
            onDidCreate: event("create"), onDidDelete: event("delete") }),
    };
    const vscode = {
        workspace, Uri: { file: uri }, Range,
        DiagnosticSeverity: { Error: 0, Warning: 1 },
        Diagnostic: class { constructor(range, message, severity) { Object.assign(this, { range, message, severity }); } },
        CodeActionKind: { QuickFix: "quickfix" },
        CodeAction: class { constructor(title, kind) { Object.assign(this, { title, kind }); } },
        WorkspaceEdit: class { replace(uri, range, text) { this.change = { uri, range, text }; } },
        CompletionItemKind: { Keyword: 1, Function: 2, Variable: 3, Snippet: 4, Unit: 5 },
        CompletionItem: class { constructor(label, kind) { Object.assign(this, { label, kind }); } },
        CompletionList: class { constructor(items, isIncomplete) { Object.assign(this, { items, isIncomplete }); } },
        SnippetString: class { constructor(value) { this.value = value; } },
        SignatureHelp: class {},
        SignatureInformation: class { constructor(label) { this.label = label; } },
        ParameterInformation: class { constructor(label) { this.label = label; } },
        languages: {
            createDiagnosticCollection: () => ({ clear: () => collection.clear(),
                set: (uri, values) => collection.set(uri.toString(), values), dispose() { collection.clear(); } }),
            registerCompletionItemProvider: (_, provider) => { providers.complete = provider; return disposable(); },
            registerSignatureHelpProvider: (_, provider) => { providers.signature = provider; return disposable(); },
            registerCodeActionsProvider: (_, provider) => { providers.actions = provider; return disposable(); },
        },
    };
    function workerFactory() {
        const pending = new Set();
        const worker = {
            disposed: false,
            request(payload) {
                return new Promise(resolve => {
                    const finish = result => { pending.delete(finish); resolve(result); };
                    pending.add(finish); jobs.push({ payload, finish, worker });
                });
            },
            dispose() { this.disposed = true; for (const finish of [...pending]) finish(undefined); },
        };
        workers.push(worker); return worker;
    }
    const context = { subscriptions: [] }, logs = [];
    registerLanguageFeatures(vscode, context, { runtime: () => ({ python: "python", cwd: "." }),
        output: { appendLine: line => logs.push(line) }, workerFactory });
    await pause();
    assert.equal(jobs.length, 2, "opening many files is bounded to two checks");
    const old = jobs.find(job => job.payload.file === root.uri.fsPath);
    assert.equal(old.payload.documents[0].source, "unsaved include");
    root.text = "good"; root.version++;
    callbacks.change({ document: root });
    assert.ok(old.worker.disposed, "editing cancels the obsolete compiler process");
    old.finish({ diagnostics: [{ message: "stale" }], dependencies: [] });
    jobs.find(job => job !== old).finish({ diagnostics: [], dependencies: [] });
    await pause();
    const current = jobs.at(-1);
    const position = { start: { line: 0, character: 0 }, end: { line: 0, character: 4 } };
    current.finish({ diagnostics: [{ file: root.uri.fsPath, range: position, message: "example",
        code: "OOC001", severity: "error", fixes: [{ title: "Repair", range: position, expected: "good", text: "fixed" }] }],
        dependencies: [include.uri.fsPath] });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(collection.get(root.uri.toString())[0].message, "example");
    const actions = providers.actions.provideCodeActions(root, new Range(0, 0, 0, 4));
    assert.equal(actions[0].edit.change.text, "fixed");
    root.text = "changed without a matching revision";
    assert.equal(providers.actions.provideCodeActions(root, new Range(0, 0, 0, 4)).length, 0);
    root.text = "good";

    const completions = providers.complete.provideCompletionItems(root, { line: 0, character: 0 });
    jobs.at(-1).finish({ items: [{ label: "input", kind: "keyword", range: position }], incomplete: false });
    assert.equal((await completions).items[0].label, "input");
    const signatures = providers.signature.provideSignatureHelp(root, { line: 0, character: 0 });
    jobs.at(-1).finish({ signatures: [{ label: "op1(plus, minus, out)", parameters: ["plus", "minus", "out"] }],
        activeSignature: 0, activeParameter: 1 });
    assert.equal((await signatures).activeParameter, 1);

    callbacks.disk(include.uri);
    assert.equal(collection.size, 0, "changed dependencies invalidate published errors immediately");
    workspace.isTrusted = false;
    callbacks.configuration({ affectsConfiguration: () => true });
    const count = jobs.length;
    await pause();
    assert.equal(jobs.length, count, "untrusted workspaces cannot start a compiler");
    assert.equal(await providers.complete.provideCompletionItems(root, { line: 0, character: 0 }), undefined);
    for (const item of context.subscriptions) item.dispose();
    assert.ok(workers.every(worker => worker.disposed));
    assert.equal(logs.length, 0);

    // Check the actual child process framing and its headless Python backend together.
    const live = new LanguageWorker(process.argv[3], process.cwd(), line => logs.push(line));
    try {
        const checked = await live.request({ method: "check", source: "R1(1k) between(a,0);" });
        assert.deepEqual(checked.diagnostics, []);
        const completed = await live.request({ method: "complete", source: "out", line: 0, column: 3 });
        assert.ok(completed.items.some(item => item.label === "output"));
        const abandoned = [];
        for (let index = 0; index < 4; index++) {
            let cancel;
            const token = { isCancellationRequested: false,
                onCancellationRequested(callback) { cancel = callback; return disposable(); } };
            abandoned.push(live.request({ method: "complete", source: "out", line: 0, column: 3 }, token));
            cancel();
        }
        assert.equal(live.pending.size, 4, "cancelled interactive requests still occupy bounded pipe slots");
        assert.equal(await live.request({ method: "complete", source: "out", line: 0, column: 3 }), undefined);
        assert.ok((await Promise.all(abandoned)).every(result => result === undefined));
    } finally { live.dispose(); }
    assert.equal(live.pending.size, 0);
    assert.equal(logs.length, 0, logs.join("\n"));
    process.stdout.write("OOC editor lifecycle and worker integration passed.\n");
}
main().catch(error => { process.stderr.write(error.stack + "\n"); process.exitCode = 1; });
