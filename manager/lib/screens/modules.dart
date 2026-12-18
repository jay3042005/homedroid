import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api.dart';
import '../poll.dart';
import '../widgets.dart';
import 'overview.dart';
import 'services.dart';

const _alpineConfirmField = 'confirmAlpineMigration';

class ModulesScreen extends StatefulWidget {
  const ModulesScreen({super.key});
  @override
  State<ModulesScreen> createState() => _ModulesScreenState();
}

class _ModulesScreenState extends State<ModulesScreen> with Polling<ModulesScreen, Map<String, dynamic>> {
  int filter = 0; // 0 installed, 1 add, 2 built-in
  String query = '';

  @override
  Future<Map<String, dynamic>> fetch() async => asMap(await apiOf(context).get('modules'));

  @override
  Widget build(BuildContext context) {
    final api = apiOf(context);
    return Scaffold(
      appBar: AppBar(
        title: const Text('Modules'),
        actions: [
          if (!api.isViewer)
            PopupMenuButton<String>(
              onSelected: (v) async {
                if (v == 'check') {
                  await runAction(context, () => api.post('modules/check-updates'), done: 'Checking for updates…');
                } else if (v == 'all') {
                  await updateWithAlpineCheck(context, () => api.post('modules/update-all'),
                      (c) => api.post('modules/update-all', {_alpineConfirmField: c}), 'Updating every app with an update');
                }
                reload(quiet: true);
              },
              itemBuilder: (_) => const [
                PopupMenuItem(value: 'check', child: Text('Check for updates')),
                PopupMenuItem(value: 'all', child: Text('Update all')),
              ],
            ),
        ],
      ),
      body: pollBody((d) {
        final job = asMap(d['job']);
        final core = asList(d['core']);
        final apps = asList(d['apps']);
        List<Map<String, dynamic>> list = switch (filter) {
          0 => apps.where((a) => a['installed'] == true).toList(),
          1 => apps.where((a) => a['installed'] != true).toList(),
          _ => core,
        };
        if (query.isNotEmpty) {
          final q = query.toLowerCase();
          list = list.where((m) => '${m['name']} ${m['description']}'.toLowerCase().contains(q)).toList();
        }
        final updates = apps.where((a) => asMap(a['update'])['status'] == 'outdated').length;
        return ListView(
          padding: const EdgeInsets.fromLTRB(16, 0, 16, 24),
          children: [
            SegmentedButton<int>(
              showSelectedIcon: false,
              segments: const [
                ButtonSegment(value: 0, label: Text('Installed')),
                ButtonSegment(value: 1, label: Text('Add')),
                ButtonSegment(value: 2, label: Text('Built-in')),
              ],
              selected: {filter},
              onSelectionChanged: (s) => setState(() => filter = s.first),
            ),
            const SizedBox(height: 12),
            TextField(
              decoration: const InputDecoration(hintText: 'Search', prefixIcon: Icon(Icons.search_rounded), isDense: true),
              onChanged: (v) => setState(() => query = v.trim()),
            ),
            if (job['running'] == true) ...[const SizedBox(height: 12), JobCard(job: job)],
            if (updates > 0 && filter == 0)
              Padding(
                padding: const EdgeInsets.only(top: 12),
                child: Text('$updates update${updates == 1 ? '' : 's'} available',
                    style: TextStyle(color: Theme.of(context).colorScheme.primary)),
              ),
            const SizedBox(height: 8),
            if (list.isEmpty)
              EmptyView(Icons.widgets_outlined, filter == 0 ? 'No apps installed yet. Add one from the Add tab.' : 'Nothing here.'),
            for (final m in list)
              Padding(
                padding: const EdgeInsets.only(top: 8),
                child: _ModuleRow(
                  m: m,
                  onTap: () async {
                    await Navigator.push(context, MaterialPageRoute(builder: (_) => ModuleDetail(id: str(m['id']), initial: m)));
                    reload(quiet: true);
                  },
                ),
              ),
          ],
        );
      }),
    );
  }
}

class _ModuleRow extends StatelessWidget {
  const _ModuleRow({required this.m, required this.onTap});
  final Map<String, dynamic> m;
  final VoidCallback onTap;
  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context).textTheme;
    final cs = Theme.of(context).colorScheme;
    final installed = m['installed'] == true;
    final enabled = m['enabled'] != false;
    final state = !installed ? 'not installed' : !enabled ? 'off' : str(m['state'], 'stopped');
    final update = asMap(m['update'])['status'] == 'outdated';
    return Panel(
      onTap: onTap,
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 14),
      child: Row(children: [
        _ModuleIcon(id: str(m['id'])),
        const SizedBox(width: 14),
        Expanded(
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Row(children: [
              Flexible(child: Text(str(m['name']), style: t.titleMedium, overflow: TextOverflow.ellipsis)),
              if (update) ...[
                const SizedBox(width: 8),
                Icon(Icons.arrow_circle_up_rounded, size: 16, color: cs.primary),
              ],
            ]),
            const SizedBox(height: 2),
            Text(str(m['description']), maxLines: 2, overflow: TextOverflow.ellipsis, style: t.bodySmall?.copyWith(color: cs.outline)),
          ]),
        ),
        const SizedBox(width: 10),
        if (installed) StateDot(state),
      ]),
    );
  }
}

class _ModuleIcon extends StatelessWidget {
  const _ModuleIcon({required this.id});
  final String id;
  @override
  Widget build(BuildContext context) {
    final api = apiOf(context);
    final cs = Theme.of(context).colorScheme;
    return ClipRRect(
      borderRadius: BorderRadius.circular(10),
      child: Container(
        width: 40,
        height: 40,
        color: cs.surfaceContainerHighest,
        child: Image.network(
          '${api.baseUrl}/module-icons/$id.png',
          fit: BoxFit.cover,
          errorBuilder: (_, _, _) => Icon(Icons.extension_rounded, color: cs.outline),
        ),
      ),
    );
  }
}

/// Some app updates move Alpine to a new release; the phone asks for an explicit yes first.
Future<void> updateWithAlpineCheck(BuildContext context, Future<dynamic> Function() first,
    Future<dynamic> Function(bool confirm) confirmed, String done) async {
  try {
    await first();
    if (context.mounted) toast(context, done);
  } on ApiException catch (e) {
    if (!context.mounted) return;
    if (e.status == 409 && e.message.contains('Alpine')) {
      final ok = await confirm(context, title: 'Upgrade Alpine Linux?', text: e.message, action: 'Upgrade');
      if (ok && context.mounted) await runAction(context, () => confirmed(true), done: done);
    } else {
      toast(context, e.message);
    }
  }
}

class ModuleDetail extends StatefulWidget {
  const ModuleDetail({super.key, required this.id, required this.initial});
  final String id;
  final Map<String, dynamic> initial;
  @override
  State<ModuleDetail> createState() => _ModuleDetailState();
}

class _ModuleDetailState extends State<ModuleDetail> with Polling<ModuleDetail, Map<String, dynamic>> {
  Map<String, dynamic>? _job;

  @override
  Future<Map<String, dynamic>> fetch() async {
    final d = asMap(await apiOf(context).get('modules'));
    _job = asMap(d['job']);
    final all = [...asList(d['core']), ...asList(d['apps'])];
    return all.firstWhere((m) => m['id'] == widget.id, orElse: () => widget.initial);
  }

  @override
  void initState() {
    super.initState();
    data = widget.initial;
    loading = false;
  }

  Future<void> _act(String action, {Object? body, String? done}) async {
    final api = apiOf(context);
    final path = 'modules/${widget.id}/$action';
    if (action == 'update') {
      await updateWithAlpineCheck(context, () => api.post(path), (c) => api.post(path, {_alpineConfirmField: c}), done ?? 'Updating');
    } else {
      await runAction(context, () => api.post(path, body), done: done);
    }
    reload(quiet: true);
  }

  Future<void> _remove(String name) async {
    var deleteData = false;
    final ok = await showDialog<bool>(
      context: context,
      builder: (c) => StatefulBuilder(
        builder: (c, set) => AlertDialog(
          title: Text('Remove $name?'),
          content: Column(mainAxisSize: MainAxisSize.min, children: [
            const Text('The app is uninstalled from the phone.'),
            CheckboxListTile(
              contentPadding: EdgeInsets.zero,
              value: deleteData,
              onChanged: (v) => set(() => deleteData = v ?? false),
              title: const Text('Also delete its data'),
            ),
          ]),
          actions: [
            TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
            FilledButton(
              style: FilledButton.styleFrom(backgroundColor: Theme.of(c).colorScheme.error),
              onPressed: () => Navigator.pop(c, true),
              child: const Text('Remove'),
            ),
          ],
        ),
      ),
    );
    if (ok == true) await _act('remove', body: {'deleteData': deleteData}, done: 'Removing $name');
  }

  Future<void> _showSecret(String what) async {
    final api = apiOf(context);
    try {
      final r = asMap(await api.get('modules/${widget.id}/$what'));
      if (!mounted) return;
      await showModalBottomSheet(
        context: context,
        showDragHandle: true,
        builder: (_) => Padding(
          padding: const EdgeInsets.fromLTRB(20, 0, 20, 28),
          child: Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text(what == 'connection' ? 'Connection details' : 'Login', style: Theme.of(context).textTheme.titleLarge),
            const SizedBox(height: 12),
            if (what == 'connection') ...[
              KeyValue('Address', api.moduleUrl((r['port'] as num?)?.toInt() ?? 0).toString(), copy: true),
              KeyValue('Username', str(r['username']), copy: true),
              KeyValue('Password', str(r['password']), copy: true, mono: true),
            ] else
              SelectableText(str(r['notice'])),
          ]),
        ),
      );
    } on ApiException catch (e) {
      if (mounted) toast(context, e.message);
    }
  }

  @override
  Widget build(BuildContext context) {
    final m = data ?? widget.initial;
    final api = apiOf(context);
    final viewer = api.isViewer;
    final t = Theme.of(context).textTheme;
    final cs = Theme.of(context).colorScheme;
    final name = str(m['name']);
    final isCore = m['kind'] == 'core';
    final installed = m['installed'] == true;
    final enabled = m['enabled'] != false;
    final state = !installed ? 'not installed' : !enabled ? 'off' : str(m['state'], 'stopped');
    final update = asMap(m['update']);
    final res = asMap(m['resources']);
    final port = (m['port'] as num?)?.toInt() ?? 0;
    final busy = _job?['running'] == true;
    final openable = installed && enabled && m['state'] == 'running' && port > 0 &&
        m['id'] != 'ssh' && m['id'] != 'ai' && m['openable'] != false && m['loginSetup'] == null;
    final services = (m['services'] as List?)?.map((e) => '$e').toList() ?? [];

    return Scaffold(
      appBar: AppBar(title: Text(name)),
      body: RefreshIndicator(
        onRefresh: reload,
        child: ListView(
          padding: const EdgeInsets.fromLTRB(16, 0, 16, 32),
          children: [
            Row(children: [
              _ModuleIcon(id: widget.id),
              const SizedBox(width: 14),
              StatePill(state),
            ]),
            const SizedBox(height: 14),
            Text(str(m['description']), style: t.bodyLarge),
            if (m['notice'] != null) ...[
              const SizedBox(height: 14),
              Panel(child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Icon(Icons.info_outline_rounded, color: cs.primary, size: 20),
                const SizedBox(width: 10),
                Expanded(child: Text(str(m['notice']))),
              ])),
            ],
            if (busy && _job != null) ...[const SizedBox(height: 14), JobCard(job: _job!)],
            const SizedBox(height: 18),
            if (!viewer)
              Wrap(spacing: 10, runSpacing: 10, children: [
                if (openable)
                  FilledButton.icon(
                    onPressed: () => launchUrl(api.moduleUrl(port), mode: LaunchMode.externalApplication),
                    icon: const Icon(Icons.open_in_new_rounded),
                    label: const Text('Open'),
                  ),
                if (!isCore && !installed)
                  FilledButton.icon(
                    onPressed: busy ? null : () => _act('install', done: 'Installing $name'),
                    icon: const Icon(Icons.download_rounded),
                    label: const Text('Install'),
                  ),
                if (installed && m['available'] != false)
                  OutlinedButton.icon(
                    onPressed: () => _act(enabled ? 'disable' : 'enable', done: enabled ? '$name turned off' : '$name turned on'),
                    icon: Icon(enabled ? Icons.stop_circle_outlined : Icons.play_circle_outline_rounded),
                    label: Text(enabled ? 'Turn off' : 'Turn on'),
                  ),
                if (!isCore && installed && update['status'] != 'current')
                  OutlinedButton.icon(
                    onPressed: busy ? null : () => _act('update', done: 'Updating $name'),
                    icon: const Icon(Icons.system_update_alt_rounded),
                    label: const Text('Update'),
                  ),
                if (m['hasConnection'] == true)
                  OutlinedButton.icon(
                    onPressed: () => _showSecret('connection'),
                    icon: const Icon(Icons.vpn_key_outlined),
                    label: const Text('Connection'),
                  ),
                if (m['hasLoginNotice'] == true)
                  OutlinedButton.icon(
                    onPressed: () => _showSecret('notice'),
                    icon: const Icon(Icons.badge_outlined),
                    label: const Text('Show login'),
                  ),
              ])
            else if (openable)
              FilledButton.icon(
                onPressed: () => launchUrl(api.moduleUrl(port), mode: LaunchMode.externalApplication),
                icon: const Icon(Icons.open_in_new_rounded),
                label: const Text('Open'),
              ),
            const SectionTitle('Details'),
            Panel(
              child: Column(children: [
                if (port > 0) KeyValue('Port', '$port', copy: true),
                if (port > 0 && installed) KeyValue('Address', api.moduleUrl(port).toString(), copy: true),
                if (m['size'] != null) KeyValue('Download size', str(m['size'])),
                if (res.isNotEmpty) KeyValue('Typical use', [str(res['ram']), str(res['cpu'])].where((s) => s.isNotEmpty).join(' · ')),
                if ((m['restarts'] as num? ?? 0) > 0) KeyValue('Restarts', str(m['restarts'])),
                if (update.isNotEmpty) ...[
                  KeyValue('Version', str(update['installedVersion'], 'unknown')),
                  KeyValue('Update', switch (str(update['status'])) {
                    'outdated' => 'Version ${str(update['availableVersion'], 'newer')} is available',
                    'current' => 'Up to date',
                    'checking' => 'Checking…',
                    'error' => 'Check failed: ${str(update['error'])}',
                    _ => str(update['status'], 'unknown'),
                  }),
                ],
                if (m['storageDir'] != null) KeyValue('Storage', str(m['storageDir'])),
                if ((m['sharedWith'] as List?)?.isNotEmpty == true) KeyValue('Shares data with', (m['sharedWith'] as List).join(', ')),
              ]),
            ),
            if (services.isNotEmpty) ...[
              const SectionTitle('Logs'),
              for (final s in services)
                Padding(
                  padding: const EdgeInsets.only(bottom: 6),
                  child: Panel(
                    padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                    onTap: () => Navigator.push(context, MaterialPageRoute(builder: (_) => LogsScreen(service: s))),
                    child: Row(children: [
                      const Icon(Icons.article_outlined, size: 20),
                      const SizedBox(width: 12),
                      Expanded(child: Text(s)),
                      const Icon(Icons.chevron_right_rounded),
                    ]),
                  ),
                ),
            ],
            if (!viewer && !isCore && installed) ...[
              const SectionTitle('Danger zone'),
              Wrap(spacing: 10, runSpacing: 10, children: [
                OutlinedButton(
                  onPressed: busy
                      ? null
                      : () async {
                          if (await confirm(context,
                              title: 'Clear $name’s data?',
                              text: 'Its settings and data are deleted and it starts fresh. The app stays installed.',
                              action: 'Clear data',
                              danger: true)) {
                            await _act('clear', done: 'Clearing $name');
                          }
                        },
                  child: const Text('Clear data'),
                ),
                OutlinedButton(
                  style: OutlinedButton.styleFrom(foregroundColor: cs.error),
                  onPressed: busy ? null : () => _remove(name),
                  child: const Text('Remove'),
                ),
              ]),
            ],
          ],
        ),
      ),
    );
  }
}
