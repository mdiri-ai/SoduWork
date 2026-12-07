import 'dart:convert';
import 'soduwork_api.dart';
import 'dart:math';
import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// Matches the PC sidebar's project organization, never task execution state.
/// The Hub owns synchronized projects; local storage is an offline cache.
class ConversationProject {
  final String id, name;
  final List<String> chatIds;
  const ConversationProject(this.id, this.name, this.chatIds);
  Map<String, dynamic> toJson() => {
    'id': id,
    'name': name,
    'chatIds': chatIds,
    'folders': <String>[],
    'collapsed': false,
    'businessProjectId': '',
  };
}

typedef _ProjectRead = ({
  List<ConversationProject> rows,
  Map<String, int> revisions,
  Set<String> localDraftIds,
  Map<String, Map<String, dynamic>> directoryRows,
  bool supportsEmptyProjects,
  bool supportsEmptyProjectWriteFence,
  String? directoryRevision,
});

// A missing deadline suppresses an unchanged draft rejected by the Hub.
typedef _DraftRetry = ({
  String fingerprint,
  int revision,
  Duration? retryAt,
});
typedef _DraftRecovery = ({
  MapEntry<String, dynamic> source,
  String id,
  Map<String, dynamic> draft,
});

class ConversationProjects {
  final String storageKey;
  final SoduWorkApi? api;
  final bool Function()? isCurrent;
  static final changes = ValueNotifier<int>(0);
  static final _writes = <String, Future<void>>{};
  static final _publishingDrafts = <String>{};
  static final _draftRetries = <String, Map<String, _DraftRetry>>{};
  static final _publicationClock = Stopwatch()..start();
  static const _publicationBackoff = Duration(seconds: 30);
  ConversationProjects(String hub, String owner, {this.api, this.isCurrent})
    : storageKey = owner.isEmpty
          ? ''
          : 'soduwork.mobile.sidebar.v1.${base64Url.encode(utf8.encode(jsonEncode([hub, owner])))}';

  void _checkScope() {
    if (isCurrent?.call() == false) {
      throw const FormatException('账号或电脑已切换，请重新打开项目。');
    }
  }

  Future<List<ConversationProject>> read() async => (await _read()).rows;

  Future<_ProjectRead> _read({bool forMutation = false}) async {
    _checkScope();
    if (storageKey.isEmpty) throw const FormatException('请先登录账号');
    if (api != null) {
      final data = await api!.conversationProjects();
      _checkScope();
      final items = (data['items'] as List).cast<Map<String, dynamic>>();
      final prefs = await SharedPreferences.getInstance();
      final supportsEmptyProjects = data['supportsEmptyProjects'] == true;
      final canGuardActive = data['supportsEmptyProjectWriteFence'] == true;
      final directoryRevision = data['directoryRevision'];
      final directory = {for (final row in items) row['id'] as String: row};
      final drafts = _emptyProjects(prefs);
      final recoveries = <_DraftRecovery>[];
      final rebases = <String, String>{};
      final hiddenDiscards = <String>{};
      final visibleDrafts = <String, dynamic>{};
      final effectiveDrafts = {...drafts};
      final occupied = {...directory.keys, ...drafts.keys};
      for (final draft in drafts.entries) {
        final remote = directory[draft.key];
        final verified = _canRebaseDraft(draft, remote, canGuardActive);
        if (draft.value['discarded'] == true) {
          if (verified) hiddenDiscards.add(draft.key);
          continue;
        }
        if (remote == null ||
            (remote['deleted'] == true &&
                remote['revision'] == draft.value['revision'])) {
          visibleDrafts[draft.key] = draft.value['name'];
        } else if (remote['deleted'] != true &&
            !_matchesPublishedDraft(draft, remote)) {
          if (verified) {
            rebases[draft.key] = draft.value['name'] as String;
          } else {
            final id = _recoveryId(draft.key, occupied);
            final local = <String, dynamic>{
              'name': draft.value['name'],
              'revision': 0,
              'recoveryOnly': true,
            };
            effectiveDrafts
              ..remove(draft.key)
              ..[id] = local;
            visibleDrafts[id] = local['name'];
            recoveries.add((source: draft, id: id, draft: local));
          }
        }
      }
      if (forMutation && recoveries.isNotEmpty) {
        await _storeRecoveredDrafts(prefs, recoveries);
      }
      _checkScope();
      final snapshot = jsonEncode({
        'version': 1,
        'projects': items
            .where((r) => r['deleted'] != true && !hiddenDiscards.contains(r['id']))
            .map(
              (r) => {
                'id': r['id'],
                'name': rebases[r['id']] ?? r['name'],
                'chatIds': r['chatIds'],
              },
            )
            .followedBy(
              visibleDrafts.entries.map(
                (draft) => {
                  'id': draft.key,
                  'name': draft.value,
                  'chatIds': <String>[],
                },
              ),
            )
            .toList(),
      });
      final rows = _decodeRows(snapshot);
      await prefs.setString(storageKey, snapshot);
      _checkScope();
      if (!forMutation && supportsEmptyProjects) {
        _scheduleDraftPublication(
          prefs, directory, effectiveDrafts, recoveries, canGuardActive,
        );
      }
      return (
        rows: rows,
        revisions: {
          if (forMutation)
            for (final item in items)
              item['id'] as String: item['revision'] as int,
        },
        localDraftIds: {...visibleDrafts.keys, ...rebases.keys},
        directoryRows: directory,
        supportsEmptyProjects: supportsEmptyProjects,
        supportsEmptyProjectWriteFence: canGuardActive,
        directoryRevision:
            forMutation && directoryRevision is String && directoryRevision.isNotEmpty
            ? directoryRevision
            : null,
      );
    }
    return (
      rows: await _readCache(),
      revisions: <String, int>{},
      localDraftIds: <String>{},
      directoryRows: const <String, Map<String, dynamic>>{},
      supportsEmptyProjects: false,
      supportsEmptyProjectWriteFence: false,
      directoryRevision: null,
    );
  }

  // Only explicitly created empty groups belong here. A missing cloud row
  // must never turn an old synchronized project into a local draft.
  Map<String, dynamic> _emptyProjects(SharedPreferences prefs) =>
      jsonDecode(prefs.getString('$storageKey:emptyProjects') ?? '{}')
          as Map<String, dynamic>;

  String _recoveryId(String original, Set<String> occupied) {
    final prefix = 'project-recovered-${original.substring(0, min(40, original.length))}';
    var id = prefix;
    var suffix = 2;
    while (!occupied.add(id)) {
      id = '$prefix-$suffix';
      suffix++;
    }
    return id;
  }

  Future<void> _storeRecoveredDrafts(
    SharedPreferences prefs,
    List<_DraftRecovery> recoveries,
  ) async {
    _checkScope();
    final latest = _emptyProjects(prefs);
    var changed = false;
    for (final recovery in recoveries) {
      if (latest.containsKey(recovery.id) ||
          jsonEncode(latest[recovery.source.key]) !=
              jsonEncode(recovery.source.value)) {
        continue;
      }
      latest
        ..remove(recovery.source.key)
        ..[recovery.id] = recovery.draft;
      changed = true;
    }
    if (changed &&
        !await prefs.setString('$storageKey:emptyProjects', jsonEncode(latest))) {
      throw StateError('项目未保存，请重试');
    }
  }

  bool _canRebaseDraft(
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? row,
    bool canGuardActive,
  ) {
    final revision = row?['revision'];
    final chatIds = row?['chatIds'];
    if (!canGuardActive ||
        row?['id'] != draft.key ||
        row?['deleted'] == true ||
        revision is! int ||
        revision == draft.value['blockedRevision'] ||
        chatIds is! List ||
        chatIds.isNotEmpty) {
      return false;
    }
    final baseName = draft.value['baseName'];
    if (baseName is String &&
        revision == draft.value['revision'] &&
        baseName == row?['name']) {
      return true;
    }
    final attemptedRevision = draft.value['attemptedRevision'];
    final attemptedNames = draft.value['attemptedNames'];
    return attemptedRevision is int &&
        revision == attemptedRevision + 1 &&
        attemptedNames is List &&
        attemptedNames.contains(row?['name']);
  }

  bool _matchesPublishedDraft(
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? row,
  ) {
    final revision = row?['revision'];
    final draftRevision = draft.value['revision'];
    final chatIds = row?['chatIds'];
    return row?['id'] == draft.key &&
        row?['deleted'] != true &&
        row?['name'] == draft.value['name'] &&
        revision is int &&
        draftRevision is int &&
        revision > draftRevision &&
        chatIds is List &&
        chatIds.isEmpty;
  }

  bool _discardConfirmed(
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? row,
  ) {
    final revision = row?['revision'];
    final attempted = draft.value['attemptedRevision'];
    return row?['id'] == draft.key &&
        row?['deleted'] == true &&
        revision is int &&
        attempted is int &&
        revision > attempted;
  }

  bool _canFenceDiscard(
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? row,
    bool canGuardActive,
  ) =>
      row == null ||
      (row['deleted'] == true &&
          row['revision'] == draft.value['attemptedRevision']) ||
      _canRebaseDraft(draft, row, canGuardActive);

  bool _mayRetryDraft(
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? row,
    bool canGuardActive,
  ) {
    final retry = _draftRetries[storageKey]?[draft.key];
    if (retry == null || retry.fingerprint != jsonEncode(draft.value)) {
      return true;
    }
    final advanced = _canRebaseDraft(draft, row, canGuardActive) &&
        (row!['revision'] as int) > retry.revision;
    final retryAt = retry.retryAt;
    if (retryAt == null) return draft.value['discarded'] == true && advanced;
    return advanced || _publicationClock.elapsed >= retryAt;
  }

  void _scheduleDraftPublication(
    SharedPreferences prefs,
    Map<String, Map<String, dynamic>> directory,
    Map<String, dynamic> drafts,
    List<_DraftRecovery> recoveries,
    bool canGuardActive,
  ) {
    if (_publishingDrafts.contains(storageKey)) return;
    final retries = _draftRetries[storageKey];
    retries?.removeWhere(
      (id, retry) => retry.fingerprint != jsonEncode(drafts[id]),
    );
    if (retries?.isEmpty == true) _draftRetries.remove(storageKey);
    final pending = drafts.entries.where((draft) {
      final row = directory[draft.key];
      if (draft.value['recoveryOnly'] == true) return false;
      if (draft.value['discarded'] == true) {
        return _discardConfirmed(draft, row) ||
            (_canFenceDiscard(draft, row, canGuardActive) &&
                _mayRetryDraft(draft, row, canGuardActive));
      }
      if (_matchesPublishedDraft(draft, row)) return true;
      if (!_mayRetryDraft(draft, row, canGuardActive)) return false;
      if (_canRebaseDraft(draft, row, canGuardActive)) return true;
      final revision = draft.value['revision'];
      return (row == null && revision == 0) ||
          (row?['deleted'] == true && row?['revision'] == revision);
    }).toList();
    if (pending.isEmpty && recoveries.isEmpty) return;

    _publishingDrafts.add(storageKey);
    _publishDrafts(prefs, directory, pending, recoveries, canGuardActive)
        .whenComplete(() {
          _publishingDrafts.remove(storageKey);
        })
        .ignore();
  }

  Future<bool> _replaceDraft(
    SharedPreferences prefs,
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? replacement,
  ) async {
    _checkScope();
    final latest = _emptyProjects(prefs);
    if (jsonEncode(latest[draft.key]) != jsonEncode(draft.value)) return false;
    if (replacement == null) {
      latest.remove(draft.key);
    } else {
      latest[draft.key] = replacement;
    }
    return prefs.setString('$storageKey:emptyProjects', jsonEncode(latest));
  }

  Future<MapEntry<String, dynamic>?> _recordDraftAttempt(
    SharedPreferences prefs,
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? row,
  ) async {
    final value = (draft.value as Map).cast<String, dynamic>();
    final revision = row?['revision'] as int? ?? value['revision'] as int;
    final previousNames = value['attemptedRevision'] == revision
        ? (value['attemptedNames'] as List?)?.cast<String>() ?? const <String>[]
        : const <String>[];
    final prepared = {
      ...value,
      'revision': revision,
      'attemptedRevision': revision,
      'attemptedNames': {...previousNames, value['name'] as String}.toList(),
      if (row != null && row['deleted'] != true) 'baseName': row['name'],
    };
    if (!await _replaceDraft(prefs, draft, prepared)) return null;
    return MapEntry(draft.key, prepared);
  }

  Future<void> _forgetPublishedDraft(
    SharedPreferences prefs,
    MapEntry<String, dynamic> draft,
  ) async {
    if (await _replaceDraft(prefs, draft, null)) {
      final retries = _draftRetries[storageKey];
      retries?.remove(draft.key);
      if (retries?.isEmpty == true) _draftRetries.remove(storageKey);
    }
  }

  void _rememberDraftFailure(
    MapEntry<String, dynamic> draft,
    int revision, {
    bool rejected = false,
  }) {
    _checkScope();
    final retries = _draftRetries.putIfAbsent(storageKey, () => {});
    retries[draft.key] = (
      fingerprint: jsonEncode(draft.value),
      revision: revision,
      retryAt: rejected
          ? null
          : _publicationClock.elapsed + _publicationBackoff,
    );
  }

  Future<Map<String, dynamic>> _writeDraftProject(
    String id, {
    required String name,
    required int revision,
    required bool deleted,
    required bool guarded,
  }) {
    final body = <String, dynamic>{
      'name': name,
      'revision': revision,
      'deleted': deleted,
    };
    if (guarded) return api!.saveEmptyConversationProject(id, body);
    return api!.saveConversationProject(id, {
      ...body,
      'keepEmpty': true,
      if (!deleted) 'chatIds': <String>[],
    });
  }

  Future<void> _refuteActiveRevision(
    SharedPreferences prefs,
    MapEntry<String, dynamic> current,
    MapEntry<String, dynamic> original,
    int revision,
  ) async {
    final value = (original.value as Map).cast<String, dynamic>();
    if (await _replaceDraft(prefs, current, {...value, 'blockedRevision': revision})) {
      _checkScope();
      changes.value++;
    }
  }

  Future<void> _fenceDiscard(
    SharedPreferences prefs,
    MapEntry<String, dynamic> draft,
    Map<String, dynamic>? row,
    bool canGuardActive,
  ) async {
    _checkScope();
    if (_discardConfirmed(draft, row)) {
      await _forgetPublishedDraft(prefs, draft);
      return;
    }
    if (!_canFenceDiscard(draft, row, canGuardActive) ||
        jsonEncode(_emptyProjects(prefs)[draft.key]) != jsonEncode(draft.value)) {
      return;
    }
    final revision = row?['revision'] as int? ?? 0;
    final result = await _writeDraftProject(
      draft.key,
      name: draft.value['name'] as String,
      revision: revision,
      deleted: true,
      guarded: row != null && row['deleted'] != true,
    );
    _checkScope();
    if (result['id'] == draft.key &&
        result['deleted'] == true &&
        result['revision'] == revision + 1) {
      await _forgetPublishedDraft(prefs, draft);
    } else {
      _rememberDraftFailure(draft, revision);
    }
  }

  Future<void> _publishDrafts(
    SharedPreferences prefs,
    Map<String, Map<String, dynamic>> directory,
    List<MapEntry<String, dynamic>> pending,
    List<_DraftRecovery> recoveries,
    bool canGuardActive,
  ) async {
    if (recoveries.isNotEmpty) {
      await _queueWrite(() => _storeRecoveredDrafts(prefs, recoveries));
    }
    final conflicts = <({MapEntry<String, dynamic> draft, int revision})>[];
    for (final draft in pending) {
      // A foreground edit can run between drafts and supersede a pending PUT.
      await _queueWrite(() async {
        _checkScope();
        if (jsonEncode(_emptyProjects(prefs)[draft.key]) !=
            jsonEncode(draft.value)) {
          return;
        }
        var tracked = draft;
        final discarded = draft.value['discarded'] == true;
        var row = directory[draft.key];
        final confirmed = discarded
            ? _discardConfirmed(draft, row)
            : _matchesPublishedDraft(draft, row);
        if (!confirmed && !_mayRetryDraft(draft, row, canGuardActive)) return;
        final guarded = _canRebaseDraft(draft, row, canGuardActive);
        final revision =
            row?['revision'] as int? ?? (discarded ? 0 : draft.value['revision'] as int);
        try {
          if (discarded) {
            await _fenceDiscard(prefs, draft, row, canGuardActive);
            return;
          }
          if (!_matchesPublishedDraft(draft, row)) {
            final prepared = await _recordDraftAttempt(prefs, draft, row);
            if (prepared == null) return;
            tracked = prepared;
            _checkScope();
            row = await _writeDraftProject(
              draft.key,
              name: tracked.value['name'] as String,
              revision: revision,
              deleted: false,
              guarded: guarded,
            );
          }
          _checkScope();
          if (_matchesPublishedDraft(tracked, row)) {
            await _forgetPublishedDraft(prefs, tracked);
          } else {
            _rememberDraftFailure(tracked, revision);
          }
        } on ApiFailure catch (error) {
          if (guarded && (error.status == 409 || error.status == 404)) {
            await _refuteActiveRevision(prefs, tracked, draft, revision);
            return;
          }
          if (!discarded &&
              (error.status == 409 || error.status == 422) &&
              !identical(tracked, draft) &&
              await _replaceDraft(
                prefs,
                tracked,
                (draft.value as Map).cast<String, dynamic>(),
              )) {
            tracked = draft;
          }
          _rememberDraftFailure(tracked, revision, rejected: error.status == 422);
          if (error.status == 409 || (discarded && error.status == 0)) {
            conflicts.add((draft: tracked, revision: revision));
          }
        } on Exception {
          _rememberDraftFailure(tracked, revision);
          if (discarded) conflicts.add((draft: tracked, revision: revision));
        }
      });
    }

    if (conflicts.isEmpty) return;
    _checkScope();
    try {
      // Check the outcome once. A discard may follow only a proven newer row.
      final data = await api!.conversationProjects();
      _checkScope();
      final items = (data['items'] as List).cast<Map<String, dynamic>>();
      final fresh = {for (final row in items) row['id'] as String: row};
      final canGuardFresh = data['supportsEmptyProjectWriteFence'] == true;
      for (final conflict in conflicts) {
        final draft = conflict.draft;
        final row = fresh[draft.key];
        await _queueWrite(() async {
          if (draft.value['discarded'] != true) {
            if (_matchesPublishedDraft(draft, row)) {
              await _forgetPublishedDraft(prefs, draft);
            }
            return;
          }
          if (_discardConfirmed(draft, row)) {
            await _forgetPublishedDraft(prefs, draft);
            return;
          }
          if (!_canRebaseDraft(draft, row, canGuardFresh)) return;
          final revision = row!['revision'] as int;
          if (revision <= conflict.revision) return;
          try {
            await _fenceDiscard(prefs, draft, row, canGuardFresh);
          } on ApiFailure catch (error) {
            if (error.status == 409 || error.status == 404) {
              await _refuteActiveRevision(prefs, draft, draft, revision);
            } else {
              _rememberDraftFailure(draft, revision, rejected: error.status == 422);
            }
          } on Exception {
            _rememberDraftFailure(draft, revision);
          }
        });
      }
    } on Exception {
      // The directory already returned to the caller. Keep the pending drafts.
    }
  }

  Future<List<ConversationProject>> _readCache() async {
    if (storageKey.isEmpty) throw const FormatException('请先登录账号');
    final raw = (await SharedPreferences.getInstance()).getString(storageKey);
    return raw == null ? [] : _decodeRows(raw);
  }

  List<ConversationProject> _decodeRows(String raw) {
    final data = jsonDecode(raw);
    if (data is! Map || data['version'] != 1 || data['projects'] is! List) {
      throw const FormatException('项目分组无法读取，原数据已保留');
    }
    final rows = <ConversationProject>[];
    final seen = <String>{};
    for (final row in data['projects']) {
      if (row is! Map ||
          row['id'] is! String ||
          row['name'] is! String ||
          row['chatIds'] is! List ||
          !seen.add(row['id'])) {
        throw const FormatException('项目分组格式不正确，原数据已保留');
      }
      rows.add(
        ConversationProject(
          row['id'],
          row['name'],
          List<String>.unmodifiable((row['chatIds'] as List).cast<String>()),
        ),
      );
    }
    return rows;
  }

  Future<void> _change(
    void Function(List<ConversationProject>) change, {
    bool membership = false,
  }) {
    if (storageKey.isEmpty) {
      return Future.error(const FormatException('请先登录账号'));
    }
    return _queueWrite(() async {
      final directory = await _read(forMutation: true);
      final rows = directory.rows;
      final revisions = directory.revisions;
      _checkScope();
      final before = {for (final row in rows) row.id: row};
      change(rows);
      if (api != null) {
        for (final row in rows) {
          for (final id in row.chatIds) {
            if (before[row.id]?.chatIds.contains(id) ?? false) continue;
            if (id.startsWith('account:pc-') ||
                id.startsWith('pc-') ||
                id.startsWith('member:')) {
              throw const FormatException('这条电脑会话尚未同步到账号，请先在电脑端整理。');
            }
          }
        }
        final prefs = await SharedPreferences.getInstance();
        final drafts = _emptyProjects(prefs);
        final draftUpdates = <String, Map<String, dynamic>?>{};
        final edits = <({
          String id,
          ConversationProject? before,
          ConversationProject? after,
          Map<String, dynamic> body,
        })>[];

        for (final id in {...before.keys, ...rows.map((r) => r.id)}) {
          final matches = rows.where((r) => r.id == id);
          final after = matches.isEmpty ? null : matches.first;
          final previous = before[id];
          if (jsonEncode(previous?.toJson()) == jsonEncode(after?.toJson())) {
            continue;
          }
          final body = <String, dynamic>{
            'name': after?.name ?? previous!.name,
            'revision': revisions[id] ?? 0,
            if (directory.supportsEmptyProjects) 'keepEmpty': true,
            'deleted': after == null,
          };
          if (after != null && !listEquals(previous?.chatIds, after.chatIds)) {
            body['chatIds'] = after.chatIds;
          }
          final local = drafts[id];
          if (local != null &&
              directory.localDraftIds.contains(id) &&
              (after == null || after.chatIds.isEmpty)) {
            final entry = (local as Map).cast<String, dynamic>();
            draftUpdates[id] = after != null
                ? {...entry, 'name': after.name}
                : entry['attemptedNames'] is List
                ? {...entry, 'discarded': true}
                : null;
          } else {
            edits.add((id: id, before: previous, after: after, body: body));
          }
        }

        void recordSaved(
          String id,
          ConversationProject? after,
          Map<String, dynamic> result,
        ) {
          draftUpdates[id] =
              after != null && after.chatIds.isEmpty && result['deleted'] == true
              ? {'name': after.name, 'revision': result['revision']}
              : null;
        }

        final directoryRevision = directory.directoryRevision;
        if (directoryRevision == null && edits.length > 1) {
          throw const FormatException('当前 Hub 不支持批量整理项目，请更新 Hub 后重试。');
        }
        if (edits.isNotEmpty &&
            directoryRevision != null &&
            (membership || edits.length > 1)) {
          _checkScope();
          final result = await api!.saveConversationProjectBatch(
            directoryRevision,
            [for (final edit in edits) {'id': edit.id, ...edit.body}],
          );
          _checkScope();
          final items = result['items'];
          if (items is! List ||
              items.length != edits.length ||
              items.any((item) =>
                  item is! Map<String, dynamic> ||
                  item['id'] is! String ||
                  item['revision'] is! int)) {
            throw const FormatException('项目保存结果不完整，请刷新后重试。');
          }
          final saved = {
            for (final item in items.cast<Map<String, dynamic>>())
              item['id'] as String: item,
          };
          if (edits.any((edit) => !saved.containsKey(edit.id))) {
            throw const FormatException('项目保存结果不完整，请刷新后重试。');
          }
          final confirmed = {
            for (final row in _decodeRows(jsonEncode({
              'version': 1,
              'projects': saved.values.where((item) => item['deleted'] != true).toList(),
            })))
              row.id: row,
          };
          for (final edit in edits) {
            recordSaved(edit.id, edit.after, saved[edit.id]!);
          }
          for (var i = rows.length - 1; i >= 0; i--) {
            final id = rows[i].id;
            if (!saved.containsKey(id)) continue;
            final row = confirmed[id];
            if (row != null) {
              rows[i] = row;
            } else if (draftUpdates[id] == null) {
              rows.removeAt(i);
            }
          }
        } else if (edits.isNotEmpty) {
          final edit = edits.single;
          _checkScope();
          try {
            final result = await api!.saveConversationProject(edit.id, edit.body);
            _checkScope();
            recordSaved(edit.id, edit.after, result);
          } on ApiFailure catch (error) {
            final after = edit.after;
            if (edit.before != null ||
                after == null ||
                after.chatIds.isNotEmpty ||
                error.status != 422 ||
                error.message != '只有包含云端会话的分组才会同步') {
              rethrow;
            }
            draftUpdates[edit.id] = {'name': after.name, 'revision': 0};
          }
        }
        if (draftUpdates.isNotEmpty) {
          _checkScope();
          final latest = _emptyProjects(prefs);
          final discards = <MapEntry<String, dynamic>>[];
          for (final entry in draftUpdates.entries) {
            if (jsonEncode(latest[entry.key]) != jsonEncode(drafts[entry.key])) {
              continue;
            }
            final update = entry.value;
            if (update == null) {
              latest.remove(entry.key);
            } else {
              latest[entry.key] = update;
              if (update['discarded'] == true) {
                discards.add(MapEntry(entry.key, update));
              }
            }
          }
          if (!await prefs.setString(
            '$storageKey:emptyProjects',
            jsonEncode(latest),
          )) {
            throw StateError('项目未保存，请重试');
          }
          if (directory.supportsEmptyProjects && discards.isNotEmpty) {
            // This runs after the current edit in the same account's write queue.
            _publishDrafts(
              prefs,
              directory.directoryRows,
              discards,
              [],
              directory.supportsEmptyProjectWriteFence,
            ).ignore();
          }
        }
      }
      _checkScope();
      if (!await (await SharedPreferences.getInstance()).setString(
        storageKey,
        jsonEncode({
          'version': 1,
          'projects': rows.map((r) => r.toJson()).toList(),
        }),
      )) {
        throw StateError('项目未保存，请重试');
      }
      changes.value++;
    }, onError: () {
      if (isCurrent?.call() != false) changes.value++;
    });
  }

  Future<void> _queueWrite(
    Future<void> Function() action, {
    void Function()? onError,
  }) {
    final operation = (_writes[storageKey] ?? Future<void>.value()).then(
      (_) => action(),
    );
    late final Future<void> pending;
    void release() {
      if (identical(_writes[storageKey], pending)) {
        _writes.remove(storageKey);
      }
    }

    pending = operation.then<void>(
      (_) => release(),
      onError: (Object _, StackTrace _) {
        release();
        onError?.call();
      },
    );
    _writes[storageKey] = pending;
    return operation;
  }

  Future<void> save(String name, {String? id}) async {
    if (id == null) {
      await create(name);
    } else {
      await _save(name, id, create: false);
    }
  }

  Future<String> create(String name) async {
    final id =
        'project-${DateTime.now().microsecondsSinceEpoch}-${Random.secure().nextInt(1 << 30)}';
    await _save(name, id, create: true);
    return id;
  }

  Future<void> _save(String name, String id, {required bool create}) =>
      _change((rows) {
        name = name.trim();
        if (name.isEmpty || name.runes.length > 80) {
          throw const FormatException('项目名称需要1至80个字');
        }
        if (rows.any(
          (r) => r.id != id && r.name.toLowerCase() == name.toLowerCase(),
        )) {
          throw const FormatException('已有同名项目，请换一个名称');
        }
        if (create) {
          if (rows.length >= 100) throw const FormatException('最多创建100个项目');
          rows.add(ConversationProject(id, name, const []));
        } else {
          final i = rows.indexWhere((r) => r.id == id);
          if (i < 0) throw const FormatException('项目已移除，请刷新');
          rows[i] = ConversationProject(id, name, rows[i].chatIds);
        }
      });

  Future<void> assign(
    String id,
    List<String> chats, {
    List<String>? expectedChatIds,
    Map<String, Set<String>> equivalentIds = const {},
  }) => _change((rows) {
    if (!rows.any((r) => r.id == id)) throw const FormatException('项目已移除，请刷新');
    if (expectedChatIds != null &&
        !setEquals(
          expectedChatIds.toSet(),
          rows.firstWhere((r) => r.id == id).chatIds.toSet(),
        )) {
      throw const FormatException('项目已在其他设备更新，请刷新后重新整理。');
    }
    final unique = chats.toSet().toList();
    if (unique.length > 1000) throw const FormatException('单个项目最多整理1000个会话');
    for (var i = 0; i < rows.length; i++) {
      final r = rows[i];
      rows[i] = ConversationProject(
        r.id,
        r.name,
        r.id == id
            ? unique
            : r.chatIds
                  .where(
                    (c) => !unique.any(
                      (id) =>
                          id == c || (equivalentIds[id]?.contains(c) ?? false),
                    ),
                  )
                  .toList(),
      );
    }
  }, membership: true);

  /// Move one logical conversation without replacing other project members.
  Future<void> moveChat(String? target, String? chatId, Set<String> aliases) =>
      _change((rows) {
        if (target != null && !rows.any((r) => r.id == target)) {
          throw const FormatException('项目已移除，请刷新');
        }
        if (target != null &&
            (chatId == null ||
                chatId.startsWith('account:pc-') ||
                chatId.startsWith('member:'))) {
          throw const FormatException('这条电脑会话尚未同步到账号，请先在电脑端整理。');
        }
        for (var i = 0; i < rows.length; i++) {
          final row = rows[i];
          final ids = row.chatIds.where((id) => !aliases.contains(id)).toList();
          if (row.id == target) ids.add(chatId!);
          rows[i] = ConversationProject(row.id, row.name, ids.toSet().toList());
        }
      }, membership: true);

  Future<void> remove(String id) =>
      _change((rows) => rows.removeWhere((r) => r.id == id));
}
