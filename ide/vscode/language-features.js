// Keep expensive validation off the extension host and separate from completions.
// A changed buffer cancels its old check; only matching source revisions publish.
const { spawn } = require("node:child_process");
const path = require("node:path");

class LanguageWorker {
    constructor(python, cwd, report) {
        Object.assign(this, { python, cwd, report });
        this.pending = new Map();
        this.serial = 0;
    }

    start() {
        if (this.child) return;
        const child = spawn(this.python, ["-X", "utf8", "-m", "circuitlab.tooling.language_service"], {
            cwd: this.cwd, windowsHide: true, stdio: ["pipe", "pipe", "pipe"],
        });
        this.child = child;
        let buffer = "";
        child.stdout.setEncoding("utf8");
        child.stdout.on("data", chunk => {
            if (this.child !== child) return;
            buffer += chunk;
            if (buffer.length > 8 * 1024 * 1024) { this.dispose(); return; }
            let end;
            while ((end = buffer.indexOf("\n")) >= 0) {
                const line = buffer.slice(0, end);
                buffer = buffer.slice(end + 1);
                try {
                    const response = JSON.parse(line);
                    const pending = this.pending.get(response.id);
                    if (!pending) continue;
                    clearTimeout(pending.timer);
                    pending.cancel?.dispose();
                    this.pending.delete(response.id);
                    if (response.error && !pending.cancelled) this.report(response.error);
                    pending.resolve(response.result);
                } catch { this.report("Invalid response from the OOC language service."); }
            }
        });
        const failed = error => {
            if (this.child !== child) return;
            if (error) this.report(error.message);
            this.dispose();
        };
        child.once("error", failed);
        child.once("exit", () => failed());
        child.stdin.on("error", failed);
        child.stderr.on("data", data => this.report(data.toString().trim()));
    }

    request(payload, token, timeout = 15000) {
        if (token?.isCancellationRequested || this.pending.size >= 4) return Promise.resolve(undefined);
        const id = ++this.serial;
        const text = JSON.stringify({ id, ...payload }) + "\n";
        if (Buffer.byteLength(text, "utf8") > 8 * 1024 * 1024) {
            this.report("Editor snapshot exceeds the language service's 8 MiB request limit.");
            return Promise.resolve(undefined);
        }
        this.start();
        return new Promise(resolve => {
            const timer = setTimeout(() => {
                this.report("Background check timed out; edit or save to retry. Increase OOC: Diagnostics Timeout for large projects.");
                this.dispose();
            }, timeout);
            const cancel = token?.onCancellationRequested(() => {
                // Retain the slot until its reply: abandoned suggestions must not
                // turn rapid typing into an unbounded queue in the Python pipe.
                const pending = this.pending.get(id);
                if (pending) pending.cancelled = true;
                resolve(undefined);
            });
            this.pending.set(id, { resolve, timer, cancel });
            this.child.stdin.write(text, "utf8", error => { if (error) this.dispose(); });
        });
    }

    dispose() {
        const child = this.child;
        this.child = undefined;
        if (child) { child.stdin.end(); child.kill(); }
        for (const request of this.pending.values()) {
            clearTimeout(request.timer);
            request.cancel?.dispose();
            request.resolve(undefined);
        }
        this.pending.clear();
    }
}

function registerLanguageFeatures(vscode, context, {
    runtime, output, workerFactory = (...args) => new LanguageWorker(...args),
}) {
    const selector = { language: "ooc" };
    const diagnostics = vscode.languages.createDiagnosticCollection("ooc-live");
    const documents = () => vscode.workspace.textDocuments;
    const fileKey = name => {
        const resolved = path.resolve(name);
        return process.platform === "win32" ? resolved.toLowerCase() : resolved;
    };
    const relevant = document => document.languageId === "ooc" ||
        /\.(ckt|txt)$/i.test(document.uri.fsPath);
    const config = document => vscode.workspace.getConfiguration("ooc", document.uri);
    const bounds = value => new vscode.Range(value.start.line, value.start.character,
        value.end.line, value.end.character);
    const states = new Map(), interactive = new Map(), queued = new Map();
    const idle = [];
    const fixes = new Map();
    let disposed = false, running = 0, diskRevision = 0;
    let lastReport;
    const report = message => {
        if (message && message !== lastReport) output.appendLine(`OOC language service: ${message}`);
        lastReport = message;
    };

    function snapshot(document, method, position) {
        const linked = documents().filter(item => item !== document && item.uri.scheme === "file" && relevant(item));
        return { method, file: document.uri.scheme === "file" ? document.uri.fsPath : null,
            source: document.getText(), documents: linked.map(item => ({ file: item.uri.fsPath, source: item.getText() })),
            ...(position && { line: position.line, column: position.character }) };
    }

    function publish() {
        diagnostics.clear();
        fixes.clear();
        const byFile = new Map();
        for (const state of states.values()) {
            for (const issue of state.issues) {
                const uri = issue.file ? vscode.Uri.file(issue.file) : state.document.uri;
                const key = uri.toString();
                const entries = byFile.get(key) || { uri, problems: new Map() };
                const range = bounds(issue.range);
                const problem = new vscode.Diagnostic(range, issue.message,
                    issue.severity === "warning" ? vscode.DiagnosticSeverity.Warning : vscode.DiagnosticSeverity.Error);
                problem.source = "OOC (live)";
                problem.code = issue.code;
                const identity = JSON.stringify([issue.range, issue.code, issue.message]);
                entries.problems.set(identity, problem);
                byFile.set(key, entries);
                const actions = fixes.get(key) || [];
                for (const fix of issue.fixes || []) {
                    if (!actions.some(item => JSON.stringify(item.fix) === JSON.stringify(fix))) actions.push({ problem, fix });
                }
                fixes.set(key, actions);
            }
        }
        for (const { uri, problems } of byFile.values()) diagnostics.set(uri, [...problems.values()]);
    }

    // At most two compiler processes, even when restoring many open editors.
    async function drain() {
        if (disposed || running >= 2 || !queued.size) return;
        const [key, job] = queued.entries().next().value;
        queued.delete(key);
        const { state, generation } = job;
        if (state.generation !== generation || state.document.isClosed) return drain();
        running++;
        const document = state.document;
        const { python, cwd } = runtime(document);
        const runtimeKey = JSON.stringify([python, cwd]);
        const available = idle.findIndex(item => item.key === runtimeKey);
        const worker = state.worker = available >= 0 ? idle.splice(available, 1)[0].worker
            : workerFactory(python, cwd, report);
        const versions = new Map(documents().filter(item => item.uri.scheme === "file")
            .map(item => [fileKey(item.uri.fsPath), item.version]));
        const diskVersion = diskRevision;
        const result = await worker.request(snapshot(document, "check"), undefined,
            Math.max(2, config(document).get("diagnosticsTimeout", 15)) * 1000);
        if (state.worker === worker) state.worker = undefined;
        if (disposed) worker.dispose();
        else {
            // Reuse warm Python imports, with at most two idle compiler processes.
            idle.push({ key: runtimeKey, worker });
            if (idle.length > 2) idle.shift().worker.dispose();
        }
        running--;
        if (!disposed && !document.isClosed && generation === state.generation && result) {
            const dependencies = new Set(result.dependencies.map(fileKey));
            const current = new Map(documents().filter(item => item.uri.scheme === "file")
                .map(item => [fileKey(item.uri.fsPath), item.version]));
            const changed = [...dependencies].some(key => versions.get(key) !== current.get(key));
            state.dependencies = dependencies;
            if (changed || diskVersion !== diskRevision) schedule(document);
            else { state.issues = result.diagnostics; publish(); }
        }
        drain();
    }

    function schedule(document) {
        if (disposed || document.languageId !== "ooc" || document.isClosed) return;
        const key = document.uri.toString();
        let state = states.get(key);
        if (!state) {
            state = { document, generation: 0, issues: [], dependencies: new Set() };
            states.set(key, state);
        }
        clearTimeout(state.timer);
        state.generation++;
        state.worker?.dispose();
        queued.delete(key);
        state.issues = [];
        publish();
        if (!vscode.workspace.isTrusted || !config(document).get("liveDiagnostics", true)) return;
        state.timer = setTimeout(() => {
            queued.set(key, { state, generation: state.generation });
            drain();
            drain();
        }, Math.max(150, config(document).get("diagnosticsDelay", 600)));
    }

    function changed(document) {
        if (!relevant(document)) return;
        schedule(document);
        if (document.uri.scheme !== "file") return;
        const key = fileKey(document.uri.fsPath);
        for (const state of states.values()) {
            if (state.document !== document && state.dependencies.has(key)) schedule(state.document);
        }
    }

    async function query(document, method, position, token) {
        if (!vscode.workspace.isTrusted || disposed) return;
        const { python, cwd } = runtime(document);
        const key = JSON.stringify([python, cwd]);
        let worker = interactive.get(key);
        if (!worker) { worker = workerFactory(python, cwd, report); interactive.set(key, worker); }
        const version = document.version;
        const diskVersion = diskRevision;
        const revisions = new Map(documents().map(item => [item.uri.toString(), item.version]));
        const result = await worker.request(snapshot(document, method, position), token);
        const unchanged = documents().every(item => revisions.get(item.uri.toString()) === item.version)
            && documents().length === revisions.size;
        if (!disposed && unchanged && diskVersion === diskRevision && !token?.isCancellationRequested
            && !document.isClosed && version === document.version) return result;
    }

    context.subscriptions.push(diagnostics, { dispose() {
        disposed = true;
        queued.clear();
        for (const state of states.values()) { clearTimeout(state.timer); state.worker?.dispose(); }
        for (const worker of interactive.values()) worker.dispose();
        for (const { worker } of idle) worker.dispose();
        idle.length = 0;
        states.clear(); fixes.clear();
    } },
    vscode.workspace.onDidOpenTextDocument(changed),
    vscode.workspace.onDidChangeTextDocument(event => changed(event.document)),
    vscode.workspace.onDidSaveTextDocument(changed),
    vscode.workspace.onDidCloseTextDocument(document => {
        const key = document.uri.toString(), state = states.get(key);
        if (state) { clearTimeout(state.timer); state.generation++; state.worker?.dispose(); }
        queued.delete(key); states.delete(key);
        changed(document); publish();
    }),
    vscode.workspace.onDidGrantWorkspaceTrust(() => documents().forEach(schedule)),
    vscode.workspace.onDidChangeConfiguration(event => {
        if (event.affectsConfiguration("ooc")) {
            for (const worker of interactive.values()) worker.dispose();
            for (const { worker } of idle) worker.dispose();
            idle.length = 0;
            interactive.clear(); documents().forEach(schedule);
        }
    }),
    vscode.languages.registerCompletionItemProvider(selector, {
        async provideCompletionItems(document, position, token) {
            const result = await query(document, "complete", position, token);
            if (!result) return;
            const kinds = { keyword: "Keyword", function: "Function", variable: "Variable", snippet: "Snippet", unit: "Unit" };
            const items = result.items.map(value => {
                const item = new vscode.CompletionItem(value.label, vscode.CompletionItemKind[kinds[value.kind]]);
                item.detail = value.detail; item.documentation = value.documentation;
                item.range = bounds(value.range);
                item.insertText = value.snippet ? new vscode.SnippetString(value.insertText) : value.insertText || value.label;
                return item;
            });
            return new vscode.CompletionList(items, !!result.incomplete);
        },
    }),
    vscode.languages.registerSignatureHelpProvider(selector, {
        async provideSignatureHelp(document, position, token) {
            const result = await query(document, "signature", position, token);
            if (!result) return;
            const help = new vscode.SignatureHelp();
            help.signatures = result.signatures.map(value => {
                const item = new vscode.SignatureInformation(value.label, value.documentation);
                item.parameters = value.parameters.map(name => new vscode.ParameterInformation(name));
                return item;
            });
            help.activeSignature = result.activeSignature; help.activeParameter = result.activeParameter;
            return help;
        },
    }, "(", ","),
    vscode.languages.registerCodeActionsProvider(selector, {
        provideCodeActions(document, range) {
            return (fixes.get(document.uri.toString()) || []).flatMap(({ problem, fix }) => {
                const target = bounds(fix.range);
                if (!range.intersection(problem.range) || document.getText(target) !== fix.expected) return [];
                const action = new vscode.CodeAction(fix.title, vscode.CodeActionKind.QuickFix);
                action.diagnostics = [problem]; action.edit = new vscode.WorkspaceEdit();
                action.edit.replace(document.uri, target, fix.text);
                return [action];
            });
        },
    }, { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] }));
    const watcher = vscode.workspace.createFileSystemWatcher("**/*.{ckt,txt}");
    function fileChanged(uri) {
        diskRevision++;
        const key = fileKey(uri.fsPath);
        for (const state of states.values()) {
            if (state.dependencies.has(key) || (state.document.uri.scheme === "file"
                && fileKey(state.document.uri.fsPath) === key)) schedule(state.document);
        }
    }
    context.subscriptions.push(watcher, watcher.onDidChange(fileChanged),
        watcher.onDidCreate(fileChanged), watcher.onDidDelete(fileChanged));
    documents().forEach(schedule);
}

module.exports = { LanguageWorker, registerLanguageFeatures };
