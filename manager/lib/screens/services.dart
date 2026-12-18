import 'package:material_ui/material_ui.dart';

import '../poll.dart';
import '../widgets.dart';

class ServicesScreen extends StatefulWidget {
  const ServicesScreen({super.key});
  @override
  State<ServicesScreen> createState() => _ServicesScreenState();
}

class _ServicesScreenState extends State<ServicesScreen> with Polling<ServicesScreen, List<Map<String, dynamic>>> {
  @override
  Future<List<Map<String, dynamic>>> fetch() async => asList(await apiOf(context).get('services'));

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Services')),
        body: pollBody((list) => ListView(
              padding: const EdgeInsets.all(16),
              children: [
                if (list.isEmpty) const EmptyView(Icons.layers_clear_rounded, 'No services are running.'),
                for (final s in list)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 6),
                    child: Panel(
                      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                      onTap: () => Navigator.push(
                          context, MaterialPageRoute(builder: (_) => LogsScreen(service: str(s['name'])))),
                      child: Row(children: [
                        StateDot(str(s['state'])),
                        const SizedBox(width: 12),
                        Expanded(child: Text(str(s['name']))),
                        Text(str(s['state']), style: TextStyle(color: stateColor(context, str(s['state'])))),
                        const Icon(Icons.chevron_right_rounded),
                      ]),
                    ),
                  ),
              ],
            )),
      );
}

class LogsScreen extends StatefulWidget {
  const LogsScreen({super.key, required this.service});
  final String service;
  @override
  State<LogsScreen> createState() => _LogsScreenState();
}

class _LogsScreenState extends State<LogsScreen> with Polling<LogsScreen, List<String>> {
  final _scroll = ScrollController();
  bool _follow = true;

  @override
  Duration get interval => const Duration(seconds: 3);

  @override
  Future<List<String>> fetch() async {
    final r = asMap(await apiOf(context).get('services/${Uri.encodeComponent(widget.service)}/logs'));
    final lines = (r['lines'] as List?)?.map((e) => '$e').toList() ?? [];
    if (_follow) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_scroll.hasClients) _scroll.jumpTo(_scroll.position.maxScrollExtent);
      });
    }
    return lines;
  }

  @override
  void dispose() {
    _scroll.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final api = apiOf(context);
    return Scaffold(
      appBar: AppBar(
        title: Text(widget.service),
        actions: [
          IconButton(
            tooltip: _follow ? 'Stop following' : 'Follow new lines',
            icon: Icon(_follow ? Icons.vertical_align_bottom_rounded : Icons.pause_rounded),
            onPressed: () => setState(() => _follow = !_follow),
          ),
          if (!api.isViewer)
            IconButton(
              tooltip: 'Restart',
              icon: const Icon(Icons.restart_alt_rounded),
              onPressed: () async {
                if (await confirm(context, title: 'Restart ${widget.service}?', text: 'The service stops and starts again.', action: 'Restart')) {
                  if (!context.mounted) return;
                  await runAction(context, () => api.post('services/${Uri.encodeComponent(widget.service)}/restart'), done: 'Restarting ${widget.service}');
                }
              },
            ),
        ],
      ),
      body: pollBody((lines) => Container(
            color: Colors.black,
            child: lines.isEmpty
                ? const Center(child: Text('No log lines yet.', style: TextStyle(color: Colors.white54)))
                : ListView.builder(
                    controller: _scroll,
                    padding: const EdgeInsets.all(12),
                    itemCount: lines.length,
                    itemBuilder: (_, i) => SelectableText(lines[i],
                        style: const TextStyle(fontFamily: 'monospace', fontSize: 11.5, color: Color(0xFFD7E0DC), height: 1.35)),
                  ),
          )),
    );
  }
}
