import 'package:material_ui/material_ui.dart';

import '../poll.dart';
import '../widgets.dart';
import 'services.dart';

class OverviewScreen extends StatefulWidget {
  const OverviewScreen({super.key});
  @override
  State<OverviewScreen> createState() => _OverviewScreenState();
}

class _OverviewScreenState extends State<OverviewScreen> with Polling<OverviewScreen, Map<String, dynamic>> {
  @override
  Future<Map<String, dynamic>> fetch() async => asMap(await apiOf(context).get('overview'));

  @override
  Widget build(BuildContext context) {
    final scope = AppScope.of(context);
    return Scaffold(
      appBar: AppBar(
        title: Text(scope.server.name),
        actions: [
          if (scope.api.isViewer)
            const Padding(padding: EdgeInsets.only(right: 12), child: Chip(label: Text('View only'))),
        ],
      ),
      body: pollBody((d) => _body(context, d)),
    );
  }

  Widget _body(BuildContext context, Map<String, dynamic> d) {
    final s = asMap(d['status']);
    final m = asMap(s['metrics']);
    final modules = asMap(d['modules']);
    final job = asMap(modules['job']);
    final services = asList(d['services']);
    final apps = asList(modules['apps']).where((a) => a['installed'] == true).toList();
    final running = apps.where((a) => a['state'] == 'running').length;
    final deploys = asList(d['deploys']);
    final t = Theme.of(context).textTheme;
    final cs = Theme.of(context).colorScheme;

    final ramTotal = (s['ramTotalMb'] as num?) ?? 0;
    final ramUsed = ramTotal - ((s['ramFreeMb'] as num?) ?? 0);
    final stTotal = (s['storageTotalMb'] as num?) ?? 0;
    final stUsed = stTotal - ((s['storageFreeMb'] as num?) ?? 0);
    final temp = (m['cpuTemp'] as num?) ?? (s['batteryTemp'] as num?);

    return ListView(
      padding: const EdgeInsets.fromLTRB(16, 0, 16, 24),
      children: [
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: 4),
          child: Text(
            '${str(s['model'])} · Android ${str(s['android'])} · Homedroid ${str(s['version'])}',
            style: t.bodyMedium?.copyWith(color: cs.outline),
          ),
        ),
        if (job['running'] == true || job['error'] != null) ...[
          const SizedBox(height: 14),
          JobCard(job: job),
        ],
        const SizedBox(height: 14),
        Row(children: [
          Expanded(child: _Stat(label: 'CPU', value: '${str(m['cpu'], '–')}%', sub: '${str(m['cores'], '?')} cores · ${str(m['thermal'], '')}')),
          const SizedBox(width: 10),
          Expanded(
              child: _Stat(
                  label: 'Battery',
                  value: '${str(s['battery'], '–')}%',
                  sub: '${s['charging'] == true ? 'Charging' : 'On battery'} · ${(s['batteryTemp'] as num?)?.toStringAsFixed(0) ?? '–'} °C',
                  warn: s['hot'] == true)),
        ]),
        const SizedBox(height: 10),
        Row(children: [
          Expanded(child: _Stat(label: 'Temperature', value: temp == null ? '–' : '${temp.toStringAsFixed(0)} °C', sub: m['cpuTemp'] != null ? 'CPU' : 'Battery', warn: s['hot'] == true)),
          const SizedBox(width: 10),
          Expanded(child: _Stat(label: 'Uptime', value: formatUptime(s['uptime'] as num?), sub: s['running'] == true ? 'Server running' : 'Server stopped')),
        ]),
        const SizedBox(height: 10),
        Panel(
          child: Column(children: [
            _Bar(label: 'Memory', used: ramUsed, total: ramTotal),
            const SizedBox(height: 14),
            _Bar(label: 'Storage', used: stUsed, total: stTotal),
            const SizedBox(height: 14),
            Row(children: [
              const Icon(Icons.south_rounded, size: 16),
              Text(' ${formatBps(m['rxBps'] as num?)}'),
              const SizedBox(width: 18),
              const Icon(Icons.north_rounded, size: 16),
              Text(' ${formatBps(m['txBps'] as num?)}'),
              const Spacer(),
              Flexible(
                child: Text((s['ips'] as List?)?.join(', ') ?? '',
                    overflow: TextOverflow.ellipsis, style: t.bodySmall?.copyWith(color: cs.outline)),
              ),
            ]),
          ]),
        ),
        SectionTitle('At a glance'),
        Panel(
          child: Column(children: [
            KeyValue('Apps running', '$running of ${apps.length} installed'),
            KeyValue('Deployments', deploys.isEmpty ? 'None' : '${deploys.where((x) => x['state'] == 'running').length} of ${deploys.length} running'),
            KeyValue('Cluster name', str(asMap(s['node'])['name'], '–')),
          ]),
        ),
        SectionTitle('Services'),
        if (services.isEmpty) const EmptyView(Icons.layers_clear_rounded, 'No services are running.'),
        for (final sv in services)
          Padding(
            padding: const EdgeInsets.only(bottom: 6),
            child: Panel(
              padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
              onTap: () => Navigator.push(context, MaterialPageRoute(builder: (_) => LogsScreen(service: str(sv['name'])))),
              child: Row(children: [
                StateDot(str(sv['state'])),
                const SizedBox(width: 12),
                Expanded(child: Text(str(sv['name']), style: t.bodyLarge)),
                if ((sv['restarts'] as num? ?? 0) > 0)
                  Text('${sv['restarts']} restarts  ', style: t.bodySmall?.copyWith(color: cs.outline)),
                Text(str(sv['state']), style: t.bodySmall?.copyWith(color: stateColor(context, str(sv['state'])))),
              ]),
            ),
          ),
      ],
    );
  }
}

class _Stat extends StatelessWidget {
  const _Stat({required this.label, required this.value, required this.sub, this.warn = false});
  final String label, value, sub;
  final bool warn;
  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context).textTheme;
    final cs = Theme.of(context).colorScheme;
    return Panel(
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Text(label, style: t.labelMedium?.copyWith(color: cs.outline)),
        const SizedBox(height: 6),
        Text(value, style: t.headlineSmall?.copyWith(fontWeight: FontWeight.w600, color: warn ? cs.error : null)),
        const SizedBox(height: 2),
        Text(sub, maxLines: 1, overflow: TextOverflow.ellipsis, style: t.bodySmall?.copyWith(color: cs.outline)),
      ]),
    );
  }
}

class _Bar extends StatelessWidget {
  const _Bar({required this.label, required this.used, required this.total});
  final String label;
  final num used, total;
  @override
  Widget build(BuildContext context) {
    final f = total > 0 ? (used / total).clamp(0.0, 1.0).toDouble() : 0.0;
    final t = Theme.of(context).textTheme;
    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      Row(children: [
        Text(label, style: t.bodyMedium),
        const Spacer(),
        Text('${formatMb(used)} of ${formatMb(total)}', style: t.bodySmall?.copyWith(color: Theme.of(context).colorScheme.outline)),
      ]),
      const SizedBox(height: 8),
      ClipRRect(
        borderRadius: BorderRadius.circular(99),
        child: LinearProgressIndicator(value: f, minHeight: 6),
      ),
    ]);
  }
}

/// The install or update the phone is working on now, with its last log lines.
class JobCard extends StatelessWidget {
  const JobCard({super.key, required this.job});
  final Map<String, dynamic> job;
  @override
  Widget build(BuildContext context) {
    final p = asMap(job['progress']);
    final pct = (p['percent'] as num?)?.toDouble();
    final log = (job['log'] as List?)?.map((e) => '$e').toList() ?? [];
    final err = job['error'];
    final cs = Theme.of(context).colorScheme;
    return Panel(
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          if (job['running'] == true)
            const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2))
          else
            Icon(Icons.error_outline_rounded, color: cs.error, size: 18),
          const SizedBox(width: 10),
          Expanded(child: Text(str(job['title'], 'Working…'), style: Theme.of(context).textTheme.titleSmall)),
        ]),
        if (job['running'] == true) ...[
          const SizedBox(height: 10),
          LinearProgressIndicator(value: pct == null ? null : pct / 100),
          if (p['subject'] != null || p['phase'] != null)
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text([str(p['phase']), str(p['subject'])].where((x) => x.isNotEmpty).join(' · '),
                  style: TextStyle(color: cs.outline, fontSize: 12)),
            ),
        ],
        if (err != null) Padding(padding: const EdgeInsets.only(top: 8), child: Text('$err', style: TextStyle(color: cs.error))),
        if (log.isNotEmpty) ...[
          const SizedBox(height: 10),
          Text(log.skip(log.length > 4 ? log.length - 4 : 0).join('\n'),
              style: TextStyle(fontFamily: 'monospace', fontSize: 11, color: cs.outline)),
        ],
      ]),
    );
  }
}
