import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../poll.dart';
import '../widgets.dart';

String describeTarget(Map<String, dynamic> t) => switch (str(t['type'])) {
      'app' => 'App ${t['id']}',
      'deploy' => 'Deployment ${t['id']}',
      'port' => 'Local port ${t['port']}',
      'static' => 'Folder ~/www/${t['path']}',
      _ => str(t['type'], 'unknown'),
    };

class DomainsScreen extends StatefulWidget {
  const DomainsScreen({super.key});
  @override
  State<DomainsScreen> createState() => _DomainsScreenState();
}

class _DomainsScreenState extends State<DomainsScreen> with Polling<DomainsScreen, Map<String, dynamic>> {
  @override
  Duration get interval => const Duration(seconds: 15);

  @override
  Future<Map<String, dynamic>> fetch() async => asMap(await apiOf(context).get('domains'));

  Future<void> _edit([Map<String, dynamic>? d]) async {
    final saved = await Navigator.push<bool>(context, MaterialPageRoute(builder: (_) => DomainEditor(domain: d)));
    if (saved == true) reload(quiet: true);
  }

  @override
  Widget build(BuildContext context) {
    final api = apiOf(context);
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      appBar: AppBar(title: const Text('Domains')),
      floatingActionButton: api.isViewer
          ? null
          : FloatingActionButton.extended(onPressed: () => _edit(), icon: const Icon(Icons.add_rounded), label: const Text('Add domain')),
      body: pollBody((d) {
        final list = asList(d['domains']);
        return ListView(
          padding: const EdgeInsets.fromLTRB(16, 0, 16, 96),
          children: [
            if (d['error'] != null)
              Padding(
                padding: const EdgeInsets.only(bottom: 8),
                child: Text('The web server reported: ${d['error']}', style: TextStyle(color: cs.error)),
              ),
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 4),
              child: Text('Each name is served by the phone’s web server on port 8080, for example through a Cloudflare tunnel.',
                  style: TextStyle(color: cs.outline)),
            ),
            if (list.isEmpty) const EmptyView(Icons.language_outlined, 'No domains yet.'),
            for (final x in list)
              Padding(
                padding: const EdgeInsets.only(top: 10),
                child: Panel(
                  onTap: api.isViewer ? null : () => _edit(x),
                  child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                    Row(children: [
                      Expanded(child: Text(str(x['host']), style: Theme.of(context).textTheme.titleMedium)),
                      Icon(x['verified'] == true ? Icons.verified_rounded : Icons.help_outline_rounded,
                          size: 18, color: x['verified'] == true ? const Color(0xFF5FD39A) : cs.outline),
                    ]),
                    const SizedBox(height: 4),
                    Text(describeTarget(asMap(x['target'])), style: TextStyle(color: cs.outline)),
                    if ((x['routes'] as List?)?.isNotEmpty == true)
                      Text('${(x['routes'] as List).length} path route(s)', style: TextStyle(color: cs.outline, fontSize: 12)),
                    if (x['verifyError'] != null)
                      Padding(padding: const EdgeInsets.only(top: 4), child: Text(str(x['verifyError']), style: TextStyle(color: cs.error, fontSize: 12))),
                    if (!api.isViewer) ...[
                      const SizedBox(height: 8),
                      Row(children: [
                        TextButton.icon(
                          onPressed: () async {
                            await runAction(context, () => api.post('domains/${x['id']}/verify'));
                            reload(quiet: true);
                          },
                          icon: const Icon(Icons.fact_check_outlined, size: 18),
                          label: const Text('Check it works'),
                        ),
                        const Spacer(),
                        IconButton(
                          tooltip: 'Delete',
                          icon: Icon(Icons.delete_outline_rounded, color: cs.error),
                          onPressed: () async {
                            if (await confirm(context, title: 'Delete ${x['host']}?', text: 'The phone stops serving this name.', action: 'Delete', danger: true)) {
                              if (!context.mounted) return;
                              await runAction(context, () => api.post('domains/${x['id']}/delete'), done: 'Deleted');
                              reload(quiet: true);
                            }
                          },
                        ),
                      ]),
                    ],
                  ]),
                ),
              ),
          ],
        );
      }),
    );
  }
}

class DomainEditor extends StatefulWidget {
  const DomainEditor({super.key, this.domain});
  final Map<String, dynamic>? domain;
  @override
  State<DomainEditor> createState() => _DomainEditorState();
}

class _DomainEditorState extends State<DomainEditor> {
  final _form = GlobalKey<FormState>();
  late final _host = TextEditingController(text: str(widget.domain?['host']));
  late String _type;
  String? _id;
  final _port = TextEditingController();
  final _path = TextEditingController();
  List<Map<String, dynamic>> _apps = [];
  List<Map<String, dynamic>> _deploys = [];
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    final t = asMap(widget.domain?['target']);
    _type = t.isEmpty ? 'app' : str(t['type'], 'app');
    _id = t['id'] as String?;
    _port.text = str(t['port']);
    _path.text = str(t['path']);
    WidgetsBinding.instance.addPostFrameCallback((_) => _loadChoices());
  }

  Future<void> _loadChoices() async {
    final api = apiOf(context);
    try {
      final m = asMap(await api.get('modules'));
      final d = asList(await api.get('deploys'));
      if (!mounted) return;
      setState(() {
        _apps = asList(m['apps']).where((a) => a['installed'] == true && (a['port'] as num? ?? 0) > 0).toList();
        _deploys = d;
      });
    } catch (_) {}
  }

  Future<void> _save() async {
    if (!_form.currentState!.validate()) return;
    final target = <String, dynamic>{'type': _type};
    switch (_type) {
      case 'app':
      case 'deploy':
        target['id'] = _id;
      case 'port':
        target['port'] = int.parse(_port.text.trim());
      case 'static':
        target['path'] = _path.text.trim();
    }
    final body = <String, dynamic>{
      'host': _host.text.trim(),
      'target': target,
      'headers': widget.domain?['headers'] ?? {},
      'routes': widget.domain?['routes'] ?? [],
      if (widget.domain != null) 'id': widget.domain!['id'],
    };
    setState(() => _busy = true);
    try {
      await apiOf(context).post('domains', body);
      if (mounted) Navigator.pop(context, true);
    } on ApiException catch (e) {
      if (mounted) toast(context, e.message);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final choices = _type == 'app'
        ? [for (final a in _apps) DropdownMenuItem(value: str(a['id']), child: Text(str(a['name'])))]
        : [for (final d in _deploys) DropdownMenuItem(value: str(d['id']), child: Text(str(d['name'])))];
    if (_id != null && !choices.any((c) => c.value == _id)) {
      choices.add(DropdownMenuItem(value: _id, child: Text(_id!)));
    }
    return Scaffold(
      appBar: AppBar(title: Text(widget.domain == null ? 'Add domain' : 'Edit domain')),
      body: Form(
        key: _form,
        child: ListView(padding: const EdgeInsets.all(16), children: [
          TextFormField(
            controller: _host,
            keyboardType: TextInputType.url,
            autocorrect: false,
            decoration: const InputDecoration(labelText: 'Domain name', hintText: 'jellyfin.prozygent.me'),
            validator: (v) => (v ?? '').trim().contains('.') ? null : 'Enter a name like blog.example.com',
          ),
          const SizedBox(height: 16),
          SegmentedButton<String>(
            showSelectedIcon: false,
            segments: const [
              ButtonSegment(value: 'app', label: Text('App')),
              ButtonSegment(value: 'deploy', label: Text('Deploy')),
              ButtonSegment(value: 'port', label: Text('Port')),
              ButtonSegment(value: 'static', label: Text('Folder')),
            ],
            selected: {_type},
            onSelectionChanged: (s) => setState(() {
              _type = s.first;
              _id = null;
            }),
          ),
          const SizedBox(height: 16),
          if (_type == 'app' || _type == 'deploy')
            DropdownButtonFormField<String>(
              initialValue: _id,
              items: choices,
              decoration: InputDecoration(labelText: _type == 'app' ? 'Installed app' : 'Deployment'),
              onChanged: (v) => setState(() => _id = v),
              validator: (v) => v == null ? 'Choose one' : null,
            ),
          if (_type == 'port')
            TextFormField(
              controller: _port,
              keyboardType: TextInputType.number,
              inputFormatters: [FilteringTextInputFormatter.digitsOnly],
              decoration: const InputDecoration(labelText: 'Local port', helperText: 'Not 8080, 8800 or 8801 (Homedroid’s own)'),
              validator: (v) {
                final p = int.tryParse(v ?? '');
                if (p == null || p < 1 || p > 65535) return 'Enter a port';
                if ([8080, 8800, 8801].contains(p)) return 'That port is Homedroid’s own';
                return null;
              },
            ),
          if (_type == 'static')
            TextFormField(
              controller: _path,
              decoration: const InputDecoration(labelText: 'Folder inside ~/www', hintText: 'blog'),
            ),
          if ((widget.domain?['routes'] as List?)?.isNotEmpty == true || asMap(widget.domain?['headers']).isNotEmpty)
            Padding(
              padding: const EdgeInsets.only(top: 14),
              child: Text('Path routes and headers set in the web dashboard are kept as they are.',
                  style: TextStyle(color: Theme.of(context).colorScheme.outline)),
            ),
          const SizedBox(height: 24),
          FilledButton(
            style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(50)),
            onPressed: _busy ? null : _save,
            child: _busy ? const SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2)) : const Text('Save'),
          ),
        ]),
      ),
    );
  }
}
