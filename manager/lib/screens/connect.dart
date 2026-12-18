import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../store.dart';
import '../widgets.dart';

class ConnectScreen extends StatefulWidget {
  const ConnectScreen({super.key, required this.store, required this.onConnected});
  final ServerStore store;
  final void Function(HomedroidApi api, ServerEntry server) onConnected;
  @override
  State<ConnectScreen> createState() => _ConnectScreenState();
}

class _ConnectScreenState extends State<ConnectScreen> {
  final _form = GlobalKey<FormState>();
  final _name = TextEditingController(text: 'My phone');
  final _url = TextEditingController();
  final _pw = TextEditingController();
  bool _busy = false;
  bool _hide = true;
  String? _error;
  List<ServerEntry> _saved = [];

  @override
  void initState() {
    super.initState();
    widget.store.list().then((v) => mounted ? setState(() => _saved = v) : null);
  }

  Future<void> _connect({ServerEntry? saved}) async {
    String url, pw, name;
    if (saved != null) {
      final p = await widget.store.password(saved.url);
      if (p == null) {
        setState(() {
          _url.text = saved.url;
          _name.text = saved.name;
          _error = 'Enter the password again for ${saved.name}.';
        });
        return;
      }
      url = saved.url;
      pw = p;
      name = saved.name;
    } else {
      if (!_form.currentState!.validate()) return;
      url = HomedroidApi.normalizeUrl(_url.text);
      pw = _pw.text;
      name = _name.text.trim().isEmpty ? Uri.parse(url).host : _name.text.trim();
    }
    setState(() {
      _busy = true;
      _error = null;
    });
    final api = HomedroidApi(baseUrl: url, password: pw);
    try {
      await api.login();
      final entry = ServerEntry(name: name, url: url);
      await widget.store.save(entry, pw);
      widget.onConnected(api, entry);
    } on ApiException catch (e) {
      api.close();
      setState(() => _error = e.retryAfter != null
          ? e.message
          : e.unauthorized
              ? 'That password is not right for this phone.'
              : e.message);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context).textTheme;
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      body: SafeArea(
        child: ListView(
          padding: const EdgeInsets.fromLTRB(24, 48, 24, 32),
          children: [
            Icon(Icons.dns_rounded, size: 34, color: cs.primary),
            const SizedBox(height: 18),
            Text('Homedroid', style: t.displaySmall?.copyWith(fontWeight: FontWeight.w600, letterSpacing: -1)),
            const SizedBox(height: 6),
            Text('Manage the server on your phone from anywhere you can reach it.',
                style: t.bodyLarge?.copyWith(color: cs.outline)),
            if (_saved.isNotEmpty) ...[
              const SectionTitle('Saved phones'),
              for (final s in _saved)
                Padding(
                  padding: const EdgeInsets.only(bottom: 8),
                  child: Panel(
                    padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                    onTap: _busy ? null : () => _connect(saved: s),
                    child: Row(children: [
                      const Icon(Icons.smartphone_rounded),
                      const SizedBox(width: 14),
                      Expanded(
                        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                          Text(s.name, style: t.titleMedium),
                          Text(s.url, style: t.bodySmall?.copyWith(color: cs.outline)),
                        ]),
                      ),
                      IconButton(
                        tooltip: 'Forget',
                        icon: const Icon(Icons.close_rounded),
                        onPressed: () async {
                          await widget.store.remove(s.url);
                          final v = await widget.store.list();
                          if (mounted) setState(() => _saved = v);
                        },
                      ),
                    ]),
                  ),
                ),
            ],
            SectionTitle(_saved.isEmpty ? 'Connect' : 'Add a phone'),
            Form(
              key: _form,
              child: Column(children: [
                TextFormField(
                  controller: _url,
                  keyboardType: TextInputType.url,
                  autocorrect: false,
                  decoration: const InputDecoration(
                    labelText: 'Address',
                    hintText: '192.168.1.105 or https://dash.example.com',
                    helperText: 'Port 8800 is added when you leave it out.',
                    prefixIcon: Icon(Icons.link_rounded),
                  ),
                  validator: (v) {
                    final u = Uri.tryParse(HomedroidApi.normalizeUrl(v ?? ''));
                    if (v == null || v.trim().isEmpty || u == null || u.host.isEmpty) {
                      return 'Enter the phone’s address';
                    }
                    if (u.scheme != 'http' && u.scheme != 'https') return 'Use http:// or https://';
                    return null;
                  },
                ),
                const SizedBox(height: 12),
                TextFormField(
                  controller: _pw,
                  obscureText: _hide,
                  autocorrect: false,
                  enableSuggestions: false,
                  decoration: InputDecoration(
                    labelText: 'Dashboard password',
                    helperText: 'Shown in the Homedroid app on the phone. A view-only password works too.',
                    prefixIcon: const Icon(Icons.key_rounded),
                    suffixIcon: IconButton(
                      icon: Icon(_hide ? Icons.visibility_rounded : Icons.visibility_off_rounded),
                      onPressed: () => setState(() => _hide = !_hide),
                    ),
                  ),
                  validator: (v) => (v == null || v.isEmpty) ? 'Enter the password' : null,
                  onFieldSubmitted: (_) => _connect(),
                ),
                const SizedBox(height: 12),
                TextFormField(
                  controller: _name,
                  decoration: const InputDecoration(labelText: 'Name', prefixIcon: Icon(Icons.label_rounded)),
                ),
              ]),
            ),
            if (_error != null) ...[
              const SizedBox(height: 16),
              Text(_error!, style: TextStyle(color: cs.error)),
            ],
            const SizedBox(height: 22),
            FilledButton(
              style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
              onPressed: _busy ? null : () => _connect(),
              child: _busy
                  ? const SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2))
                  : const Text('Connect'),
            ),
          ],
        ),
      ),
    );
  }
}
