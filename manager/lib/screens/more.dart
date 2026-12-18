import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../poll.dart';
import '../widgets.dart';
import 'root.dart';
import 'services.dart';

class MoreScreen extends StatelessWidget {
  const MoreScreen({super.key});

  @override
  Widget build(BuildContext context) {
    final scope = AppScope.of(context);
    final api = scope.api;
    final admin = api.role == 'admin';
    final t = Theme.of(context).textTheme;
    final cs = Theme.of(context).colorScheme;
    void open(Widget w) => Navigator.of(context).push(MaterialPageRoute(builder: (_) => w));
    return Scaffold(
      appBar: AppBar(title: const Text('More')),
      body: ListView(padding: const EdgeInsets.fromLTRB(16, 4, 16, 32), children: [
        Panel(
          child: Row(children: [
            CircleAvatar(
              backgroundColor: cs.primaryContainer,
              child: Icon(Icons.phone_android_rounded, color: cs.onPrimaryContainer),
            ),
            const SizedBox(width: 14),
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(scope.server.name, style: t.titleMedium),
                Text(api.baseUrl, style: t.bodySmall?.copyWith(color: cs.outline)),
                Text(admin ? 'Signed in as admin' : 'Signed in view-only',
                    style: t.bodySmall?.copyWith(color: cs.outline)),
              ]),
            ),
          ]),
        ),
        const SectionTitle('Phone'),
        _Tile(Icons.shield_outlined, 'Root features', 'Ports, CPU, charging, zram and more',
            () => open(const RootScreen())),
        _Tile(Icons.receipt_long_outlined, 'Services and logs', 'Every process the phone runs',
            () => open(const ServicesScreen())),
        _Tile(Icons.system_update_outlined, 'Homedroid update', 'Check for a new version of the app',
            () => open(const UpdateScreen())),
        _Tile(Icons.vpn_lock_outlined, 'Tailscale', 'Private access from your own devices',
            () => open(const TailscaleScreen())),
        if (admin)
          _Tile(Icons.restart_alt_rounded, 'Restart Homedroid', 'Stops and starts every module', () async {
            if (!await confirm(context,
                title: 'Restart Homedroid?',
                text: 'Every app on the phone stops for a moment and starts again.',
                action: 'Restart',
                danger: true)) {
              return;
            }
            if (!context.mounted) return;
            await runAction(context, () => api.post('/api/server/restart'), done: 'Restarting');
          }),
        const SectionTitle('This app'),
        _Tile(Icons.swap_horiz_rounded, 'Switch phone', 'Connect to another Homedroid',
            () => scope.onDisconnect(forget: false)),
        _Tile(Icons.logout_rounded, 'Sign out and forget', 'Removes this phone and its password from this app',
            () async {
          if (await confirm(context,
              title: 'Forget this phone?',
              text: 'You\'ll need the dashboard password to connect again.',
              action: 'Forget',
              danger: true)) {
            await scope.onDisconnect(forget: true);
          }
        }),
        const SizedBox(height: 28),
        Center(
          child: Text('Homedroid Manager 1.0', style: t.bodySmall?.copyWith(color: cs.outline)),
        ),
      ]),
    );
  }
}

class _Tile extends StatelessWidget {
  const _Tile(this.icon, this.title, this.subtitle, this.onTap);
  final IconData icon;
  final String title;
  final String subtitle;
  final VoidCallback onTap;
  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.only(bottom: 8),
        child: Panel(
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 14),
          onTap: onTap,
          child: Row(children: [
            Icon(icon, color: Theme.of(context).colorScheme.primary),
            const SizedBox(width: 14),
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(title, style: Theme.of(context).textTheme.titleSmall),
                Text(subtitle,
                    style: Theme.of(context).textTheme.bodySmall?.copyWith(color: Theme.of(context).colorScheme.outline)),
              ]),
            ),
            Icon(Icons.chevron_right_rounded, color: Theme.of(context).colorScheme.outline),
          ]),
        ),
      );
}

class UpdateScreen extends StatefulWidget {
  const UpdateScreen({super.key});
  @override
  State<UpdateScreen> createState() => _UpdateScreenState();
}

class _UpdateScreenState extends State<UpdateScreen> with Polling<UpdateScreen, Map<String, dynamic>> {
  bool refresh = false;
  @override
  Duration get interval => const Duration(seconds: 4);
  @override
  Future<Map<String, dynamic>> fetch() async {
    final r = asMap(await apiOf(context).get('/api/update', query: refresh ? {'refresh': '1'} : null));
    refresh = false;
    return r;
  }

  @override
  Widget build(BuildContext context) {
    final admin = apiOf(context).role == 'admin';
    return Scaffold(
      appBar: AppBar(title: const Text('Homedroid update'), actions: [
        IconButton(
          tooltip: 'Check now',
          icon: const Icon(Icons.refresh_rounded),
          onPressed: () {
            refresh = true;
            reload();
          },
        ),
      ]),
      body: pollBody((d) {
        final latest = asMap(d['latest']);
        final available = d['available'] == true;
        final state = str(d['state'], 'idle');
        final total = (d['total'] as num?) ?? 0;
        final done = (d['done'] as num?) ?? 0;
        return ListView(padding: const EdgeInsets.all(16), children: [
          Panel(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(available ? 'Version ${str(latest['version'])} is ready' : 'Homedroid is up to date',
                  style: Theme.of(context).textTheme.titleMedium),
              const SizedBox(height: 8),
              KeyValue('Installed', str(d['version'], '–')),
              if (latest.isNotEmpty) KeyValue('Newest', str(latest['version'])),
              if (str(d['checkError']).isNotEmpty) KeyValue('Check failed', str(d['checkError'])),
              if (state != 'idle') KeyValue('Install', state),
              if (str(d['error']).isNotEmpty) KeyValue('Error', str(d['error'])),
              if (state == 'downloading' && total > 0) ...[
                const SizedBox(height: 8),
                LinearProgressIndicator(value: done / total),
              ],
              if (str(d['confirmReason']).isNotEmpty) ...[
                const SizedBox(height: 8),
                const Text('Android is asking on the phone itself. Tap Install there to finish.'),
              ],
              if (admin && available && state == 'idle') ...[
                const SizedBox(height: 14),
                FilledButton.icon(
                  icon: const Icon(Icons.download_rounded),
                  label: const Text('Install on the phone'),
                  onPressed: () async {
                    await runAction(context, () => apiOf(context).post('/api/update/install'),
                        done: 'Downloading the update');
                    reload(quiet: true);
                  },
                ),
              ],
            ]),
          ),
          if (str(latest['notes']).isNotEmpty) ...[
            const SectionTitle('What\'s new'),
            Panel(child: SelectableText(str(latest['notes']))),
          ],
        ]);
      }),
    );
  }
}

class TailscaleScreen extends StatefulWidget {
  const TailscaleScreen({super.key});
  @override
  State<TailscaleScreen> createState() => _TailscaleScreenState();
}

class _TailscaleScreenState extends State<TailscaleScreen> with Polling<TailscaleScreen, Map<String, dynamic>> {
  @override
  Future<Map<String, dynamic>> fetch() async => asMap(await apiOf(context).get('/api/tailscale'));

  @override
  Widget build(BuildContext context) {
    final api = apiOf(context);
    final admin = api.role == 'admin';
    return Scaffold(
      appBar: AppBar(title: const Text('Tailscale')),
      body: pollBody((d) {
        final s = asMap(d['status']);
        final state = str(s['state'], 'Stopped');
        final enabled = d['enabled'] == true;
        final authUrl = str(s['authUrl']);
        final ips = (s['ips'] is List) ? (s['ips'] as List).join(', ') : '';
        return ListView(padding: const EdgeInsets.all(16), children: [
          Panel(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Row(children: [
                Text('Status', style: Theme.of(context).textTheme.titleMedium),
                const SizedBox(width: 10),
                StatePill(state == 'Running' ? 'running' : state),
              ]),
              const SizedBox(height: 8),
              if (!enabled) const Text('Turn on the Tailscale module on the Modules tab first.'),
              if (str(d['hostname']).isNotEmpty) KeyValue('Device name', str(d['hostname'])),
              if (str(s['dnsName']).isNotEmpty) KeyValue('Address', str(s['dnsName']), copy: true),
              if (ips.isNotEmpty) KeyValue('IPs', ips, copy: true),
              if (str(s['tailnet']).isNotEmpty) KeyValue('Tailnet', str(s['tailnet'])),
              if (s['peers'] != null) KeyValue('Devices', '${s['peersOnline'] ?? 0} online of ${s['peers']}'),
              if (str(s['error']).isNotEmpty) KeyValue('Error', str(s['error'])),
            ]),
          ),
          if (admin && enabled) ...[
            const SizedBox(height: 14),
            if (authUrl.isNotEmpty)
              FilledButton.icon(
                icon: const Icon(Icons.login_rounded),
                label: const Text('Finish Tailscale sign-in'),
                onPressed: () => launchUrl(Uri.parse(authUrl), mode: LaunchMode.externalApplication),
              )
            else if (state != 'Running')
              FilledButton(
                onPressed: () async {
                  await runAction(context, () => api.post('/api/tailscale/login'), done: 'Starting sign-in');
                  reload(quiet: true);
                },
                child: const Text('Sign in to Tailscale'),
              )
            else
              OutlinedButton(
                onPressed: () async {
                  if (!await confirm(context,
                      title: 'Sign out of Tailscale?',
                      text: 'Your devices won\'t reach this phone over Tailscale until you sign in again.',
                      action: 'Sign out',
                      danger: true)) {
                    return;
                  }
                  if (!context.mounted) return;
                  await runAction(context, () => api.post('/api/tailscale/logout'), done: 'Signed out');
                  reload(quiet: true);
                },
                child: const Text('Sign out of Tailscale'),
              ),
          ],
        ]);
      }),
    );
  }
}
