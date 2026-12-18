import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api.dart';
import '../poll.dart';
import '../widgets.dart';
import 'services.dart';

const runtimes = ['auto', 'node', 'python', 'go', 'php', 'bun', 'deno', 'static'];

class DeploysScreen extends StatefulWidget {
  const DeploysScreen({super.key});
  @override
  State<DeploysScreen> createState() => _DeploysScreenState();
}

class _DeploysScreenState extends State<DeploysScreen> with Polling<DeploysScreen, List<Map<String, dynamic>>> {
  @override
  Future<List<Map<String, dynamic>>> fetch() async => asList(await apiOf(context).get('deploys'));

  @override
  Widget build(BuildContext context) {
    final api = apiOf(context);
    return Scaffold(
      appBar: AppBar(title: const Text('Deployments')),
      floatingActionButton: api.isViewer
          ? null
          : FloatingActionButton.extended(
              onPressed: () async {
                await Navigator.push(context, MaterialPageRoute(builder: (_) => const NewDeployScreen()));
                reload(quiet: true);
              },
              icon: const Icon(Icons.add_rounded),
              label: const Text('Deploy'),
            ),
      body: pollBody((list) => ListView(
            padding: const EdgeInsets.fromLTRB(16, 0, 16, 96),
            children: [
              if (list.isEmpty)
                const EmptyView(Icons.rocket_launch_outlined,
                    'No deployments yet. Deploy a web app straight from a Git repository.'),
              for (final d in list)
                Padding(
                  padding: const EdgeInsets.only(top: 8),
                  child: Panel(
                    onTap: () async {
                      await Navigator.push(context, MaterialPageRoute(builder: (_) => DeployDetail(deploy: d)));
                      reload(quiet: true);
                    },
                    child: Row(children: [
                      StateDot(str(d['state'])),
                      const SizedBox(width: 14),
                      Expanded(
                        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                          Text(str(d['name']), style: Theme.of(context).textTheme.titleMedium),
                          const SizedBox(height: 2),
                          Text(
                            d['source'] == 'upload' ? 'Uploaded project · port ${d['port']}' : '${str(d['repo'])} · ${str(d['branch'])} · port ${d['port']}',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: TextStyle(color: Theme.of(context).colorScheme.outline, fontSize: 12),
                          ),
                          if (d['error'] != null)
                            Padding(
                              padding: const EdgeInsets.only(top: 4),
                              child: Text(str(d['error']), maxLines: 2, overflow: TextOverflow.ellipsis,
                                  style: TextStyle(color: Theme.of(context).colorScheme.error, fontSize: 12)),
                            ),
                        ]),
                      ),
                      const Icon(Icons.chevron_right_rounded),
                    ]),
                  ),
                ),
            ],
          )),
    );
  }
}

class DeployDetail extends StatefulWidget {
  const DeployDetail({super.key, required this.deploy});
  final Map<String, dynamic> deploy;
  @override
  State<DeployDetail> createState() => _DeployDetailState();
}

class _DeployDetailState extends State<DeployDetail> with Polling<DeployDetail, Map<String, dynamic>> {
  String get id => str(widget.deploy['id']);

  @override
  void initState() {
    super.initState();
    data = widget.deploy;
    loading = false;
  }

  @override
  Future<Map<String, dynamic>> fetch() async {
    final list = asList(await apiOf(context).get('deploys'));
    return list.firstWhere((d) => d['id'] == id, orElse: () => data ?? widget.deploy);
  }

  @override
  Widget build(BuildContext context) {
    final d = data ?? widget.deploy;
    final api = apiOf(context);
    final port = (d['port'] as num?)?.toInt() ?? 0;
    final env = asMap(d['env']);
    final hooks = asMap(d['hooks']);
    return Scaffold(
      appBar: AppBar(title: Text(str(d['name']))),
      body: RefreshIndicator(
        onRefresh: reload,
        child: ListView(
          padding: const EdgeInsets.fromLTRB(16, 0, 16, 32),
          children: [
            Align(alignment: Alignment.centerLeft, child: StatePill(str(d['state'], 'stopped'))),
            if (d['error'] != null) ...[
              const SizedBox(height: 12),
              Text(str(d['error']), style: TextStyle(color: Theme.of(context).colorScheme.error)),
            ],
            const SizedBox(height: 16),
            Wrap(spacing: 10, runSpacing: 10, children: [
              if (d['state'] == 'running')
                FilledButton.icon(
                  onPressed: () => launchUrl(api.moduleUrl(port), mode: LaunchMode.externalApplication),
                  icon: const Icon(Icons.open_in_new_rounded),
                  label: const Text('Open'),
                ),
              if (!api.isViewer && d['replica'] != true) ...[
                OutlinedButton.icon(
                  onPressed: () => runAction(context, () => api.post('deploys/$id/redeploy'), done: 'Deploying the latest commit'),
                  icon: const Icon(Icons.sync_rounded),
                  label: const Text('Redeploy'),
                ),
                OutlinedButton.icon(
                  onPressed: () => runAction(context, () => api.post('deploys/$id/restart'), done: 'Restarting'),
                  icon: const Icon(Icons.restart_alt_rounded),
                  label: const Text('Restart'),
                ),
              ],
              OutlinedButton.icon(
                onPressed: () => Navigator.push(context, MaterialPageRoute(builder: (_) => LogsScreen(service: 'deploy-$id'))),
                icon: const Icon(Icons.article_outlined),
                label: const Text('Logs'),
              ),
            ]),
            const SectionTitle('Details'),
            Panel(
              child: Column(children: [
                if (d['source'] != 'upload') KeyValue('Repository', str(d['repo'])),
                if (d['source'] != 'upload') KeyValue('Branch', str(d['branch'])),
                KeyValue('Port', '$port'),
                KeyValue('Address', api.moduleUrl(port).toString(), copy: true),
                KeyValue('Runtime', d['detected'] != null && d['runtime'] == 'auto' ? 'auto (${d['detected']})' : str(d['runtime'])),
                if (str(d['build']).isNotEmpty) KeyValue('Build', str(d['build']), mono: true),
                if (str(d['start']).isNotEmpty) KeyValue('Start', str(d['start']), mono: true),
                if (d['commit'] != null) KeyValue('Commit', str(d['commit']), mono: true),
                KeyValue('Auto-deploy', d['autoDeploy'] == true ? 'On' : 'Off'),
                KeyValue('Restarts', str(d['restarts'], '0')),
                if (env.isNotEmpty) KeyValue('Environment', env.keys.join(', ')),
              ]),
            ),
            if (hooks.isNotEmpty) ...[
              const SectionTitle('Deploy hooks'),
              Panel(
                child: Column(children: [
                  KeyValue('Deploy', '${api.baseUrl}${hooks['deploy']}', copy: true, mono: true),
                  KeyValue('GitHub', '${api.baseUrl}${hooks['github']}', copy: true, mono: true),
                ]),
              ),
            ],
            if (!api.isViewer && d['replica'] != true) ...[
              const SectionTitle('Danger zone'),
              Align(
                alignment: Alignment.centerLeft,
                child: OutlinedButton(
                  style: OutlinedButton.styleFrom(foregroundColor: Theme.of(context).colorScheme.error),
                  onPressed: () async {
                    if (await confirm(context,
                        title: 'Delete ${d['name']}?',
                        text: 'The app stops and its files on the phone are deleted. The Git repository is not touched.',
                        action: 'Delete',
                        danger: true)) {
                      if (!context.mounted) return;
                      final ok = await runAction(context, () => api.delete('deploys/$id'), done: 'Deleting ${d['name']}');
                      if (ok != null && context.mounted) Navigator.pop(context);
                    }
                  },
                  child: const Text('Delete deployment'),
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }
}

class NewDeployScreen extends StatefulWidget {
  const NewDeployScreen({super.key});
  @override
  State<NewDeployScreen> createState() => _NewDeployScreenState();
}

class _NewDeployScreenState extends State<NewDeployScreen> {
  final _form = GlobalKey<FormState>();
  final _name = TextEditingController();
  final _repo = TextEditingController();
  final _branch = TextEditingController(text: 'main');
  final _port = TextEditingController(text: '3000');
  final _build = TextEditingController();
  final _start = TextEditingController();
  final _env = TextEditingController();
  String _runtime = 'auto';
  bool _auto = false;
  bool _busy = false;

  Map<String, String>? _parseEnv() {
    final out = <String, String>{};
    for (final raw in _env.text.split('\n')) {
      final line = raw.trim();
      if (line.isEmpty || line.startsWith('#')) continue;
      final i = line.indexOf('=');
      if (i <= 0) return null;
      out[line.substring(0, i).trim()] = line.substring(i + 1);
    }
    return out;
  }

  Future<void> _submit() async {
    if (!_form.currentState!.validate()) return;
    final env = _parseEnv()!;
    setState(() => _busy = true);
    final api = apiOf(context);
    try {
      final r = asMap(await api.post('deploys', {
        'name': _name.text.trim(),
        'source': 'git',
        'repo': _repo.text.trim(),
        'branch': _branch.text.trim(),
        'port': int.parse(_port.text.trim()),
        'runtime': _runtime,
        'build': _build.text.trim(),
        'start': _start.text.trim(),
        'env': env,
        'autoDeploy': _auto,
      }));
      if (!mounted) return;
      await showDialog(
        context: context,
        builder: (c) => AlertDialog(
          title: const Text('Deploying'),
          content: Column(mainAxisSize: MainAxisSize.min, crossAxisAlignment: CrossAxisAlignment.start, children: [
            const Text('Save these now: the phone shows them only this once. They let CI or GitHub start a deploy.'),
            const SizedBox(height: 12),
            KeyValue('Deploy token', str(r['token']), copy: true, mono: true),
            KeyValue('Webhook secret', str(r['webhookSecret']), copy: true, mono: true),
          ]),
          actions: [FilledButton(onPressed: () => Navigator.pop(c), child: const Text('Done'))],
        ),
      );
      if (mounted) Navigator.pop(context);
    } on ApiException catch (e) {
      if (mounted) toast(context, e.message);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('New deployment')),
        body: Form(
          key: _form,
          child: ListView(
            padding: const EdgeInsets.all(16),
            children: [
              TextFormField(
                controller: _name,
                decoration: const InputDecoration(labelText: 'Name', hintText: 'my-site'),
                validator: (v) => (v ?? '').trim().isEmpty ? 'Give it a name' : null,
              ),
              const SizedBox(height: 12),
              TextFormField(
                controller: _repo,
                keyboardType: TextInputType.url,
                autocorrect: false,
                decoration: const InputDecoration(labelText: 'Git repository', hintText: 'https://github.com/you/app.git'),
                validator: (v) {
                  final s = (v ?? '').trim();
                  return s.startsWith('https://') || s.startsWith('git@') ? null : 'Use an https:// or git@ address';
                },
              ),
              const SizedBox(height: 12),
              Row(children: [
                Expanded(child: TextFormField(controller: _branch, decoration: const InputDecoration(labelText: 'Branch'))),
                const SizedBox(width: 12),
                Expanded(
                  child: TextFormField(
                    controller: _port,
                    keyboardType: TextInputType.number,
                    inputFormatters: [FilteringTextInputFormatter.digitsOnly],
                    decoration: const InputDecoration(labelText: 'Port'),
                    validator: (v) {
                      final p = int.tryParse(v ?? '');
                      return p == null || p < 1024 || p > 65535 ? '1024–65535' : null;
                    },
                  ),
                ),
              ]),
              const SizedBox(height: 12),
              DropdownButtonFormField<String>(
                initialValue: _runtime,
                decoration: const InputDecoration(labelText: 'Runtime'),
                items: [for (final r in runtimes) DropdownMenuItem(value: r, child: Text(r == 'auto' ? 'Detect from the repo' : r))],
                onChanged: (v) => setState(() => _runtime = v ?? 'auto'),
              ),
              const SizedBox(height: 12),
              TextFormField(controller: _build, decoration: const InputDecoration(labelText: 'Build command (optional)', hintText: 'npm run build')),
              const SizedBox(height: 12),
              TextFormField(controller: _start, decoration: const InputDecoration(labelText: 'Start command (optional)', hintText: 'node server.js --port \$PORT')),
              const SizedBox(height: 12),
              TextFormField(
                controller: _env,
                minLines: 3,
                maxLines: 8,
                autocorrect: false,
                style: const TextStyle(fontFamily: 'monospace'),
                decoration: const InputDecoration(labelText: 'Environment variables (optional)', hintText: 'KEY=value\nOTHER=value', alignLabelWithHint: true),
                validator: (_) {
                  final e = _parseEnv();
                  if (e == null) return 'One KEY=value per line';
                  if (e.keys.any((k) => !RegExp(r'^[A-Za-z_][A-Za-z0-9_]*$').hasMatch(k))) return 'Names use letters, digits and _';
                  return null;
                },
              ),
              SwitchListTile(
                contentPadding: EdgeInsets.zero,
                title: const Text('Redeploy on every push'),
                subtitle: const Text('Uses the GitHub webhook or deploy hook'),
                value: _auto,
                onChanged: (v) => setState(() => _auto = v),
              ),
              const SizedBox(height: 16),
              FilledButton(
                style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(50)),
                onPressed: _busy ? null : _submit,
                child: _busy ? const SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2)) : const Text('Deploy'),
              ),
            ],
          ),
        ),
      );
}
