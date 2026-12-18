import 'package:material_ui/material_ui.dart';

import '../poll.dart';
import '../widgets.dart';

/// What each known root feature is called, what it does, and how its settings look.
class _Spec {
  const _Spec(this.title, this.text, {this.fields = const [], this.actions = const {}});
  final String title;
  final String text;
  final List<_Field> fields;
  final Map<String, String> actions; // action id -> button label
}

enum _Kind { toggle, number, text, choice, time, days }

class _Field {
  const _Field(this.key, this.label, this.kind, {this.def, this.hint, this.choicesFrom, this.unit});
  final String key;
  final String label;
  final _Kind kind;
  final Object? def;
  final String? hint;
  final String? choicesFrom; // a list in the feature's status
  final String? unit;
}

const _specs = <String, _Spec>{
  'keep-alive': _Spec('Keep modules alive',
      'Stops Android from putting Homedroid to sleep or killing its background processes.'),
  'ports': _Spec('Standard ports', 'Lets apps answer on the usual ports, like 80 for web and 53 for DNS.', fields: [
    _Field('http', 'Web on port 80', _Kind.toggle, def: true),
    _Field('https', 'Secure web on port 443', _Kind.toggle, def: false),
    _Field('dns', 'DNS on port 53', _Kind.toggle, def: false),
  ]),
  'repeater-routing': _Spec('Repeater without a proxy',
      'Routes devices on the phone\'s hotspot straight through its Wi-Fi.'),
  'disks': _Spec('USB disks', 'Mounts USB drives so apps can store data on them. Pick mount points in the dashboard.',
      actions: {'scan': 'Look for disks'}),
  'cpu': _Spec('CPU power profile', 'Sets how the processor trades speed for battery and heat.',
      fields: [_Field('governor', 'Profile', _Kind.choice, def: '', choicesFrom: 'governors')],
      actions: {'scan': 'Check the phone'}),
  'reboot': _Spec('Scheduled reboot', 'Restarts the phone at a quiet time to keep it fresh.', fields: [
    _Field('time', 'Time', _Kind.time, def: '04:00'),
    _Field('days', 'Days', _Kind.days, def: <int>[]),
    _Field('minUptimeHours', 'Only after running for', _Kind.number, def: 12, unit: 'hours'),
  ]),
  'chroot': _Spec('Run modules with chroot (experimental)', 'Runs modules in a root chroot instead of the app sandbox.',
      actions: {'retry': 'Try again'}),
  'charge-current': _Spec('Charge current limit', 'Caps how fast the battery charges, so it stays cooler when always plugged in.',
      fields: [_Field('ma', 'Limit', _Kind.number, def: 1000, unit: 'mA', hint: '100 to 6000')],
      actions: {'scan': 'Check the charger'}),
  'thermal-guard': _Spec('Thermal guard', 'Pauses chosen apps when the battery gets hot, then starts them again once it cools.',
      fields: [
        _Field('high', 'Pause at', _Kind.number, def: 45, unit: '°C'),
        _Field('low', 'Resume at', _Kind.number, def: 40, unit: '°C'),
      ]),
  'wifi-watchdog': _Spec('Wi-Fi watchdog', 'Restarts Wi-Fi when the router stops answering.', fields: [
    _Field('failures', 'Failed checks before restart', _Kind.number, def: 3, hint: '2 to 10'),
    _Field('target', 'Address to check', _Kind.text, def: '', hint: 'Your router, left empty'),
  ]),
  'zram': _Spec('Compressed RAM swap (zram)', 'Gives the phone more usable memory by compressing what isn\'t used.',
      fields: [
        _Field('sizeMb', 'Size', _Kind.number, def: 0, unit: 'MB', hint: '0 keeps the phone\'s own'),
        _Field('algorithm', 'Compression', _Kind.choice, def: '', choicesFrom: 'algorithms'),
        _Field('swappiness', 'Swappiness', _Kind.number, def: -1, hint: '-1 keeps the phone\'s own'),
      ],
      actions: {'scan': 'Check the phone'}),
  'root-updates': _Spec('Install updates as root', 'Installs Homedroid updates without asking you to tap Install.'),
};

const _stateText = {
  'unavailable': 'This phone isn\'t rooted, or no su app was found.',
  'off': 'Root features are off.',
  'pending': 'Waiting for the root prompt on the phone. Allow it there.',
  'granted': 'Root access is granted.',
  'denied': 'Root access was denied. Allow Homedroid in your root manager, then try again.',
};

class RootScreen extends StatefulWidget {
  const RootScreen({super.key});
  @override
  State<RootScreen> createState() => _RootScreenState();
}

class _RootScreenState extends State<RootScreen> with Polling<RootScreen, Map<String, dynamic>> {
  @override
  Duration get interval => const Duration(seconds: 8);

  @override
  Future<Map<String, dynamic>> fetch() async => asMap(await apiOf(context).get('/api/root'));

  Future<void> _post(String path, Map<String, dynamic> body, {String? done}) async {
    final api = apiOf(context);
    final r = await runAction(context, () => api.post(path, body), done: done);
    if (r is Map && mounted) setState(() => data = Map<String, dynamic>.from(r));
    reload(quiet: true);
  }

  @override
  Widget build(BuildContext context) {
    final admin = apiOf(context).role == 'admin';
    return Scaffold(
      appBar: AppBar(title: const Text('Root features')),
      body: pollBody((d) {
        final state = str(d['state'], 'unavailable');
        final enabled = d['enabled'] == true;
        final ready = state == 'granted';
        final features = asMap(d['features']);
        final ids = [
          ..._specs.keys.where(features.containsKey),
          ...features.keys.where((k) => !_specs.containsKey(k)),
        ];
        return ListView(padding: const EdgeInsets.fromLTRB(16, 8, 16, 32), children: [
          Panel(
            child: Row(children: [
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Row(children: [
                    Text('Root access', style: Theme.of(context).textTheme.titleMedium),
                    const SizedBox(width: 10),
                    StatePill(state),
                  ]),
                  const SizedBox(height: 6),
                  Text(_stateText[state] ?? state,
                      style: TextStyle(color: Theme.of(context).colorScheme.outline)),
                  if (str(d['detail']).isNotEmpty) ...[
                    const SizedBox(height: 4),
                    Text(str(d['detail']), style: Theme.of(context).textTheme.bodySmall),
                  ],
                ]),
              ),
              Switch(
                value: enabled,
                onChanged: !admin || (state == 'unavailable' && !enabled)
                    ? null
                    : (on) async {
                        if (!on &&
                            !await confirm(context,
                                title: 'Turn off root features?',
                                text: 'Every root feature is undone until you turn this back on.',
                                action: 'Turn off',
                                danger: true)) {
                          return;
                        }
                        if (!context.mounted) return;
                        await _post('/api/root', {'enabled': on},
                            done: on ? 'Root features on' : 'Root features off');
                      },
              ),
            ]),
          ),
          const SectionTitle('Features'),
          if (!ready)
            Padding(
              padding: const EdgeInsets.fromLTRB(4, 0, 4, 12),
              child: Text('Turn on root features and grant root access to use these.',
                  style: TextStyle(color: Theme.of(context).colorScheme.outline)),
            ),
          for (final id in ids) ...[
            _FeatureCard(
              id: id,
              f: asMap(features[id]),
              ready: ready,
              admin: admin,
              onPost: _post,
            ),
            const SizedBox(height: 10),
          ],
        ]);
      }),
    );
  }
}

class _FeatureCard extends StatelessWidget {
  const _FeatureCard({required this.id, required this.f, required this.ready, required this.admin, required this.onPost});
  final String id;
  final Map<String, dynamic> f;
  final bool ready;
  final bool admin;
  final Future<void> Function(String path, Map<String, dynamic> body, {String? done}) onPost;

  @override
  Widget build(BuildContext context) {
    final spec = _specs[id];
    final on = f['enabled'] == true;
    final last = asMap(f['last']);
    final status = asMap(f['status']);
    final t = Theme.of(context).textTheme;
    final cs = Theme.of(context).colorScheme;
    final hasSettings = (spec?.fields.isNotEmpty ?? false) || (spec == null && asMap(f['settings']).isNotEmpty);
    final summary = _statusLine(id, status);
    return Panel(
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(spec?.title ?? id, style: t.titleSmall),
              const SizedBox(height: 4),
              Text(spec?.text ?? 'A root feature this app doesn\'t know yet.',
                  style: t.bodySmall?.copyWith(color: cs.outline)),
            ]),
          ),
          Switch(
            value: on,
            onChanged: !admin || (!ready && !on)
                ? null
                : (v) => onPost('/api/root/$id', {'enabled': v}, done: v ? 'Turned on' : 'Turned off'),
          ),
        ]),
        if (summary != null) ...[
          const SizedBox(height: 8),
          Text(summary, style: t.bodySmall),
        ],
        if (last.isNotEmpty && str(last['detail']).isNotEmpty) ...[
          const SizedBox(height: 8),
          Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Icon(last['ok'] == true ? Icons.check_circle_outline_rounded : Icons.error_outline_rounded,
                size: 16, color: last['ok'] == true ? const Color(0xFF5FD39A) : cs.error),
            const SizedBox(width: 6),
            Expanded(child: Text(str(last['detail']), style: t.bodySmall)),
          ]),
        ],
        if (admin && (hasSettings || (spec?.actions.isNotEmpty ?? false))) ...[
          const SizedBox(height: 10),
          Wrap(spacing: 8, runSpacing: 8, children: [
            if (hasSettings)
              OutlinedButton.icon(
                icon: const Icon(Icons.tune_rounded, size: 18),
                label: const Text('Settings'),
                onPressed: () => _openSettings(context, spec),
              ),
            for (final a in (spec?.actions ?? const <String, String>{}).entries)
              TextButton(
                onPressed: ready ? () => onPost('/api/root/$id/${a.key}', {}, done: 'Done') : null,
                child: Text(a.value),
              ),
          ]),
        ],
      ]),
    );
  }

  String? _statusLine(String id, Map<String, dynamic> s) {
    switch (id) {
      case 'thermal-guard':
        if (s['tempC'] == null) return null;
        return 'Battery ${s['tempC']} °C${s['paused'] == true ? ', apps paused' : ''}';
      case 'charge-current':
        if (s['currentMa'] == null) return null;
        return 'Charging at ${s['currentMa']} mA';
      case 'wifi-watchdog':
        return s['gateway'] != null ? 'Router ${s['gateway']}' : null;
      default:
        return null;
    }
  }

  Future<void> _openSettings(BuildContext context, _Spec? spec) async {
    final settings = asMap(f['settings']);
    final status = asMap(f['status']);
    final fields = spec?.fields ??
        [
          for (final e in settings.entries)
            if (e.value is bool)
              _Field(e.key, e.key, _Kind.toggle, def: false)
            else if (e.value is num)
              _Field(e.key, e.key, _Kind.number, def: 0)
            else if (e.value is String)
              _Field(e.key, e.key, _Kind.text, def: ''),
        ];
    final result = await showModalBottomSheet<Map<String, dynamic>>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (c) => _SettingsSheet(
        title: spec?.title ?? id,
        fields: fields,
        settings: settings,
        status: status,
        thermalModules: id == 'thermal-guard' ? asList(status['modules']) : null,
      ),
    );
    if (result != null) await onPost('/api/root/$id', {'settings': result}, done: 'Saved');
  }
}

class _SettingsSheet extends StatefulWidget {
  const _SettingsSheet(
      {required this.title, required this.fields, required this.settings, required this.status, this.thermalModules});
  final String title;
  final List<_Field> fields;
  final Map<String, dynamic> settings;
  final Map<String, dynamic> status;
  final List<Map<String, dynamic>>? thermalModules;
  @override
  State<_SettingsSheet> createState() => _SettingsSheetState();
}

class _SettingsSheetState extends State<_SettingsSheet> {
  late final Map<String, dynamic> values = {...widget.settings};
  final Map<String, TextEditingController> ctl = {};

  @override
  void initState() {
    super.initState();
    for (final f in widget.fields) {
      values.putIfAbsent(f.key, () => f.def);
      if (f.kind == _Kind.number || f.kind == _Kind.text || f.kind == _Kind.time) {
        ctl[f.key] = TextEditingController(text: str(values[f.key]));
      }
    }
    if (widget.thermalModules != null) values.putIfAbsent('modules', () => <String>[]);
  }

  @override
  void dispose() {
    for (final c in ctl.values) {
      c.dispose();
    }
    super.dispose();
  }

  Widget _field(_Field f) {
    switch (f.kind) {
      case _Kind.toggle:
        return SwitchListTile(
          contentPadding: EdgeInsets.zero,
          title: Text(f.label),
          value: values[f.key] == true,
          onChanged: (v) => setState(() => values[f.key] = v),
        );
      case _Kind.number:
      case _Kind.text:
      case _Kind.time:
        return Padding(
          padding: const EdgeInsets.symmetric(vertical: 6),
          child: TextField(
            controller: ctl[f.key],
            keyboardType: f.kind == _Kind.number
                ? const TextInputType.numberWithOptions(signed: true)
                : f.kind == _Kind.time
                    ? TextInputType.datetime
                    : TextInputType.text,
            decoration: InputDecoration(
              labelText: f.label,
              helperText: f.kind == _Kind.time ? '24-hour, like 04:00' : f.hint,
              hintText: f.key == 'target' ? str(widget.status['gateway']) : null,
              suffixText: f.unit,
            ),
          ),
        );
      case _Kind.choice:
        final choices = (widget.status[f.choicesFrom] is List)
            ? (widget.status[f.choicesFrom] as List).map((e) => '$e').toList()
            : <String>[];
        final cur = str(values[f.key]);
        if (cur.isNotEmpty && !choices.contains(cur)) choices.insert(0, cur);
        return Padding(
          padding: const EdgeInsets.symmetric(vertical: 6),
          child: DropdownButtonFormField<String>(
            initialValue: cur,
            decoration: InputDecoration(
                labelText: f.label,
                helperText: choices.isEmpty ? 'Use "Check the phone" first to list the choices.' : null),
            items: [
              const DropdownMenuItem(value: '', child: Text('Leave as the phone sets it')),
              for (final c in choices) DropdownMenuItem(value: c, child: Text(c)),
            ],
            onChanged: (v) => setState(() => values[f.key] = v ?? ''),
          ),
        );
      case _Kind.days:
        const names = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
        final days = (values[f.key] is List) ? (values[f.key] as List).map((e) => (e as num).toInt()).toSet() : <int>{};
        return Padding(
          padding: const EdgeInsets.symmetric(vertical: 6),
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text('${f.label} (none picked means every day)', style: Theme.of(context).textTheme.bodySmall),
            const SizedBox(height: 6),
            Wrap(spacing: 6, children: [
              for (var i = 0; i < 7; i++)
                FilterChip(
                  label: Text(names[i]),
                  selected: days.contains(i),
                  onSelected: (s) => setState(() {
                    s ? days.add(i) : days.remove(i);
                    values[f.key] = days.toList()..sort();
                  }),
                ),
            ]),
          ]),
        );
    }
  }

  void _save() {
    final out = <String, dynamic>{...values};
    for (final f in widget.fields) {
      final c = ctl[f.key];
      if (c == null) continue;
      if (f.kind == _Kind.number) {
        final n = num.tryParse(c.text.trim());
        if (n == null) {
          toast(context, '${f.label} needs a number');
          return;
        }
        out[f.key] = n is double && n == n.roundToDouble() ? n.toInt() : n;
      } else {
        out[f.key] = c.text.trim();
      }
    }
    Navigator.pop(context, out);
  }

  @override
  Widget build(BuildContext context) {
    final mods = widget.thermalModules;
    final chosen = (values['modules'] is List) ? (values['modules'] as List).map((e) => '$e').toSet() : <String>{};
    return Padding(
      padding: EdgeInsets.fromLTRB(20, 0, 20, 20 + MediaQuery.viewInsetsOf(context).bottom),
      child: SingleChildScrollView(
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          Text(widget.title, style: Theme.of(context).textTheme.titleLarge),
          const SizedBox(height: 12),
          for (final f in widget.fields) _field(f),
          if (mods != null) ...[
            const SizedBox(height: 10),
            Text('Apps to pause when hot', style: Theme.of(context).textTheme.bodySmall),
            for (final m in mods)
              CheckboxListTile(
                contentPadding: EdgeInsets.zero,
                title: Text(str(m['name'], str(m['id']))),
                value: chosen.contains(str(m['id'])),
                onChanged: (v) => setState(() {
                  v == true ? chosen.add(str(m['id'])) : chosen.remove(str(m['id']));
                  values['modules'] = chosen.toList();
                }),
              ),
            if (mods.isEmpty)
              Text('No installed apps to pick yet.', style: TextStyle(color: Theme.of(context).colorScheme.outline)),
          ],
          const SizedBox(height: 18),
          FilledButton(onPressed: _save, child: const Text('Save')),
        ]),
      ),
    );
  }
}
