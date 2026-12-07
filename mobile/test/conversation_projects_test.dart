import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:soduwork_mobile/core/conversation_projects.dart';
import 'package:soduwork_mobile/core/device_store.dart';
import 'package:soduwork_mobile/core/soduwork_api.dart';

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));
  test(
    'cloud-only Hub keeps empty projects on this device until the first cloud chat',
    () async {
      final api = _Api()..cloudOnly = true;
      ConversationProjects open(String account) =>
          ConversationProjects('https://hub.test', account, api: api);
      final id = await open('alice').create('空项目');
      expect((await open('alice').read()).last.id, id);
      expect((await open('bob').read()).any((row) => row.id == id), isFalse);
      await open('alice').save('新名称', id: id);
      expect((await open('alice').read()).last.name, '新名称');
      final discarded = await open('alice').create('临时项目');
      await open('alice').remove(discarded);
      expect(
        (await open('alice').read()).any((row) => row.id == discarded),
        isFalse,
      );
      await open('alice').moveChat(id, 'cloud-task:one', {});
      expect(api.rows.last['chatIds'], ['cloud-task:one']);
      await open('alice').moveChat(null, null, {'cloud-task:one'});
      expect((await open('alice').read()).last.name, '新名称');
      await open('alice').moveChat(id, 'cloud-task:two', {});
      expect(api.rows.last['chatIds'], ['cloud-task:two']);
      api.rows.last['deleted'] = true;
      expect((await open('alice').read()).any((row) => row.id == id), isFalse);
    },
  );
  test('upgraded Hub publishes only explicit empty drafts and preserves newer tombstones', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final local = await store.create('Created before upgrade');
    final erased = await store.create('Removed on PC');
    api.rows.add({'id': erased, 'name': '', 'chatIds': [], 'revision': 3, 'deleted': true});
    api.cloudOnly = false;
    api.supportsEmpty = true;
    final rows = await store.read();
    expect(rows.any((row) => row.id == erased), isFalse);
    expect(rows.any((row) => row.id == local), isTrue);
    await pumpEventQueue();
    expect(api.rows.singleWhere((row) => row['id'] == local)['name'], 'Created before upgrade');
    final count = api.writes.length;
    await store.read();
    await pumpEventQueue();
    expect(api.writes, hasLength(count));
    await store.save('Renamed on mobile', id: local);
    await store.moveChat(local, 'cloud-task:two', {});
    await store.moveChat(null, null, {'cloud-task:two'});
    expect(api.rows.singleWhere((row) => row['id'] == local)['deleted'], isFalse);
    await store.remove(local);
    expect(api.rows.singleWhere((row) => row['id'] == local)['deleted'], isTrue);
  });
  test(
    'single-chat moves send one batch that preserves unseen members and removes all aliases',
    () async {
      final api = _Api()
        ..supportsEmpty = true
        ..directoryRevision = 'directory-1';
      api.rows.first['chatIds'] = ['member:opaque', 'task:one', 'account:copy'];
      api.rows.add({
        'id': 'project-two',
        'name': 'Two',
        'revision': 1,
        'chatIds': ['task:other'],
      });
      final store = ConversationProjects('https://hub.test', 'alice', api: api);
      await store.moveChat('project-two', 'cloud-task:one', {
        'task:one',
        'account:copy',
        'cloud-task:one',
      });
      expect(api.writes, isEmpty);
      expect(api.batches.single['directoryRevision'], 'directory-1');
      expect(
        (api.batches.single['edits'] as List)
            .map((edit) => [edit['id'], edit['revision']]),
        [
          ['project-one', 2],
          ['project-two', 1],
        ],
      );
      expect(api.rows.first['chatIds'], ['member:opaque']);
      expect(api.rows.last['chatIds'], ['task:other', 'cloud-task:one']);
      await store.moveChat(null, 'cloud-task:one', {'cloud-task:one'});
      expect(api.writes, isEmpty);
      expect(api.batches, hasLength(2));
      expect(api.batches.last['edits'], hasLength(1));
      expect(api.rows.last['chatIds'], ['task:other']);
      await expectLater(
        store.moveChat('project-two', 'account:pc-transport', {}),
        throwsFormatException,
      );
    },
  );

  test('project reads share one pending draft publication without waiting', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Pending');
    api.upgrade();
    final started = Completer<void>();
    final release = Completer<void>();
    api.beforeWrite = (id) async {
      if (id != draft) return;
      if (!started.isCompleted) started.complete();
      await release.future;
    };
    final callsBefore = api.writes.length;
    List<ConversationProject>? first;
    List<ConversationProject>? second;
    final firstRead = store.read().then((rows) => first = rows);
    await started.future;
    final otherStore = ConversationProjects('https://hub.test', 'alice', api: api);
    final secondRead = otherStore.read().then((rows) => second = rows);
    try {
      await pumpEventQueue();
      expect(first?.map((row) => row.id), ['project-one', draft]);
      expect(second?.map((row) => row.id), ['project-one', draft]);
      expect(api.writes, hasLength(callsBefore + 1));
      expect(api.rows.map((row) => row['id']), ['project-one']);
    } finally {
      release.complete();
      await Future.wait([firstRead, secondRead]);
      await pumpEventQueue();
    }
    expect(api.rows.last['id'], draft);
  });

  test('an edit supersedes a later draft before its queued publication', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final first = await store.create('One');
    final second = await store.create('Two');
    api.upgrade();
    final started = Completer<void>();
    final release = Completer<void>();
    api.beforeWrite = (id) async {
      if (id != first) return;
      started.complete();
      await release.future;
    };
    final writesBefore = api.writes.length;

    await store.read();
    await started.future;
    final remove = store.remove(second);
    release.complete();
    await remove;
    await pumpEventQueue();

    expect(api.writes, hasLength(writesBefore + 1));
    expect(api.rows.map((row) => row['id']), ['project-one', first]);
    expect(await _pendingDrafts(store), isEmpty);
  });

  test('a rejected draft remains editable and deletable on an upgraded Hub', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Pending');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == draft) throw const ApiFailure('Draft rejected', status: 422);
    };
    final callsBefore = api.writes.length;

    expect((await store.read()).map((row) => row.id), ['project-one', draft]);
    await pumpEventQueue();
    expect((await _pendingDrafts(store))[draft]['name'], 'Pending');
    expect(api.rows.map((row) => row['id']), ['project-one']);

    await store.save('Renamed locally', id: draft);
    expect((await _pendingDrafts(store))[draft]['name'], 'Renamed locally');
    await store.remove(draft);
    expect(await _pendingDrafts(store), isEmpty);
    expect(api.writes, hasLength(callsBefore + 1));
    final cached = await ConversationProjects('https://hub.test', 'alice').read();
    expect(cached.map((row) => row.id), ['project-one']);
  });

  test('unchanged rejected drafts are not retried after publication completes', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Original name');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == draft) throw const ApiFailure('Draft rejected', status: 422);
    };
    final writesBefore = api.writes.length;

    for (var read = 0; read < 3; read++) {
      await store.read();
      await pumpEventQueue();
    }
    expect(api.writes, hasLength(writesBefore + 1));
    expect((await _pendingDrafts(store))[draft]['name'], 'Original name');

    await store.save('New name', id: draft);
    api.beforeWrite = null;
    await store.read();
    await pumpEventQueue();
    expect(api.rows.last['name'], 'New name');
    expect(await _pendingDrafts(store), isEmpty);
    expect(api.writes, hasLength(writesBefore + 2));
  });

  test('a failed conflict refresh preserves the readable directory and draft', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Pending conflict');
    api.upgrade();
    final readsBefore = api.reads;
    final writesBefore = api.writes.length;
    api.beforeWrite = (id) {
      if (id == draft) throw const ApiFailure('Conflict', status: 409);
    };
    api.beforeRead = (read) {
      if (read == readsBefore + 2) {
        throw const ApiFailure('Unavailable', status: 503);
      }
    };

    expect((await store.read()).map((row) => row.id), ['project-one', draft]);
    await pumpEventQueue();
    expect(api.reads, readsBefore + 2);
    expect(api.writes, hasLength(writesBefore + 1));
    expect((await _pendingDrafts(store))[draft]['name'], 'Pending conflict');
    final cached = await ConversationProjects('https://hub.test', 'alice').read();
    expect(cached.map((row) => row.id), ['project-one', draft]);
  });

  test('a timed-out draft does not block publishing another draft', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final first = await store.create('One');
    final second = await store.create('Two');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == first) throw TimeoutException('Draft request timed out');
    };

    expect((await store.read()).map((row) => row.id), ['project-one', first, second]);
    await pumpEventQueue();
    expect(api.rows.map((row) => row['id']), ['project-one', second]);
    expect((await _pendingDrafts(store)).keys, [first]);
    final writesAfterFailure = api.writes.length;
    for (var read = 0; read < 3; read++) {
      await store.read();
      await pumpEventQueue();
    }
    expect(api.writes, hasLength(writesAfterFailure));
  });

  test('one conflict refresh confirms only the matching persisted draft', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final confirmed = await store.create('Confirmed');
    final unresolved = await store.create('Unresolved');
    api.upgrade();
    final readsBefore = api.reads;
    final writesBefore = api.writes.length;
    api.beforeWrite = (id) {
      api.rows.add({
        'id': id,
        'name': id == confirmed ? 'Confirmed' : 'Unresolved',
        'revision': 1,
        'chatIds': id == confirmed ? <String>[] : ['task:other'],
      });
      throw const ApiFailure('Conflict', status: 409);
    };

    await store.read();
    await pumpEventQueue();
    expect((await _pendingDrafts(store)).keys, [unresolved]);
    expect(api.reads, readsBefore + 2);
    expect(api.writes, hasLength(writesBefore + 2));
  });

  test('an account change prevents late publication from clearing or continuing', () async {
    final api = _Api()..cloudOnly = true;
    var current = true;
    final store = ConversationProjects(
      'https://hub.test',
      'alice',
      api: api,
      isCurrent: () => current,
    );
    final first = await store.create('One');
    final second = await store.create('Two');
    api.upgrade();
    final started = Completer<void>();
    final release = Completer<void>();
    api.beforeWrite = (id) async {
      if (id != first) return;
      if (!started.isCompleted) started.complete();
      await release.future;
    };
    final writesBefore = api.writes.length;

    final read = store.read();
    await started.future;
    current = false;
    release.complete();
    await read;
    await pumpEventQueue();
    expect(api.writes, hasLength(writesBefore + 1));
    expect(api.rows.map((row) => row['id']), ['project-one', first]);
    expect((await _pendingDrafts(store)).keys, [first, second]);
  });

  test('a late acknowledgement preserves a newer local draft fingerprint', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Original');
    api.upgrade();
    final started = Completer<void>();
    final release = Completer<void>();
    api.beforeWrite = (id) async {
      if (id != draft) return;
      if (!started.isCompleted) started.complete();
      await release.future;
    };

    final read = store.read();
    await started.future;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
        '${store.storageKey}:emptyProjects',
        jsonEncode({draft: {'name': 'Changed elsewhere', 'revision': 0}}),
      );
    } finally {
      release.complete();
      await read;
      await pumpEventQueue();
    }
    expect(api.rows.last['name'], 'Original');
    expect((await _pendingDrafts(store))[draft]['name'], 'Changed elsewhere');
  });


  test('late publication is rebased with a CAS for the visible newer name', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Original name');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == draft) throw TimeoutException('No acknowledgement');
    };
    await store.read();
    await pumpEventQueue();
    await store.save('New name', id: draft);
    await store.read();
    await pumpEventQueue();

    api.beforeWrite = null;
    api.rows.add({
      'id': draft,
      'name': 'Original name',
      'revision': 1,
      'chatIds': <String>[],
    });
    final visible = (await store.read()).singleWhere((row) => row.id == draft);
    expect(visible.name, 'New name');
    await pumpEventQueue();

    expect(api.writes.last['revision'], 1);
    expect(api.rows.last['name'], 'New name');
    expect(api.rows.last['revision'], 2);
    expect(await _pendingDrafts(store), isEmpty);
  });

test('discard fences an already-winning old create without another foreground read', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Discard me');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == draft) throw TimeoutException('No acknowledgement');
    };
    await store.read();
    await pumpEventQueue();
    final writesBefore = api.writes.length;
    var delivered = false;
    api.beforeWrite = (id) {
      if (id == draft && !delivered) {
        delivered = true;
        api.rows.add({
          'id': draft,
          'name': 'Discard me',
          'revision': 1,
          'chatIds': <String>[],
        });
      }
    };

    await store.remove(draft);
    await pumpEventQueue();

    expect(api.writes.skip(writesBefore).map((write) => write['revision']), [0, 1]);
    expect(api.writes.last['deleted'], isTrue);
    expect(api.rows.last['revision'], 2);
    expect(api.rows.last['deleted'], isTrue);
    expect((await store.read()).map((row) => row.id), ['project-one']);
    expect(await _pendingDrafts(store), isEmpty);
  });

  test('discard fences an absent row before its old create can arrive', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Discard me');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == draft) throw TimeoutException('No acknowledgement');
    };
    await store.read();
    await pumpEventQueue();
    api.beforeWrite = null;

    await store.remove(draft);
    await pumpEventQueue();

    expect(api.writes.last['revision'], 0);
    expect(api.rows.last['revision'], 1);
    expect(api.rows.last['deleted'], isTrue);
    await expectLater(
      api.saveConversationProject(draft, {
        'name': 'Discard me',
        'revision': 0,
        'deleted': false,
        'keepEmpty': true,
        'chatIds': <String>[],
      }),
      throwsA(isA<ApiFailure>().having((error) => error.status, 'status', 409)),
    );
    expect(api.rows.last['deleted'], isTrue);
    expect(await _pendingDrafts(store), isEmpty);
  });

  test('a lost discard acknowledgement is retired by a newer tombstone', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Discard me');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == draft) throw const ApiFailure('No acknowledgement');
    };
    await store.read();
    await pumpEventQueue();
    final writesBefore = api.writes.length;
    final readsBefore = api.reads;

    await store.remove(draft);
    await pumpEventQueue();
    expect(api.reads, readsBefore + 2);
    expect((await _pendingDrafts(store))[draft]['discarded'], isTrue);
    expect(api.writes, hasLength(writesBefore + 1));

    api.rows.add({
      'id': draft,
      'name': '',
      'revision': 1,
      'deleted': true,
      'chatIds': <String>[],
    });
    expect((await store.read()).map((row) => row.id), ['project-one']);
    await pumpEventQueue();

    expect(api.writes, hasLength(writesBefore + 1));
    expect(await _pendingDrafts(store), isEmpty);
  });

  test('a conflicting live project with members preserves a separate recoverable draft', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final draft = await store.create('Attempted name');
    api.upgrade();
    api.beforeWrite = (id) {
      if (id == draft) throw TimeoutException('No acknowledgement');
    };
    await store.read();
    await pumpEventQueue();
    await store.save('Local intent', id: draft);
    final writesBefore = api.writes.length;

    api.beforeWrite = null;
    api.rows.add({
      'id': draft,
      'name': 'Attempted name',
      'revision': 1,
      'chatIds': ['cloud-task:other'],
    });
    final rows = await store.read();
    final separate = rows.singleWhere((row) => row.name == 'Local intent');
    expect(separate.id, isNot(draft));
    expect(rows.singleWhere((row) => row.id == draft).chatIds, ['cloud-task:other']);
    await pumpEventQueue();
    expect((await _pendingDrafts(store)).keys, [separate.id]);
    expect((await store.read()).singleWhere((row) => row.id == separate.id).name, 'Local intent');
    await store.save('Recovered local intent', id: separate.id);
    expect((await _pendingDrafts(store))[separate.id]['name'], 'Recovered local intent');
    await store.remove(separate.id);

    expect(api.writes, hasLength(writesBefore));
    expect(api.rows.last['name'], 'Attempted name');
    expect(api.rows.last['chatIds'], ['cloud-task:other']);
    expect(await _pendingDrafts(store), isEmpty);
  });

  test('a recovered draft can receive a conversation without changing the original project', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final original = await store.create('Local intent');
    api.upgrade();
    api.rows.add({
      'id': original,
      'name': 'From PC',
      'revision': 1,
      'chatIds': ['cloud-task:existing'],
    });
    final recovered = (await store.read()).singleWhere(
      (row) => row.name == 'Local intent',
    );
    await pumpEventQueue();
    api.directoryRevision = 'before-recovered-move';

    await store.moveChat(recovered.id, 'cloud-task:new', {});

    expect(api.batches, hasLength(1));
    final edits = api.batches.single['edits'] as List;
    expect(edits, hasLength(1));
    expect(edits.single['id'], recovered.id);
    expect(edits.single['revision'], 0);
    expect(api.rows.last['chatIds'], ['cloud-task:new']);
    final originalRow = api.rows.singleWhere((row) => row['id'] == original);
    expect(originalRow['chatIds'], ['cloud-task:existing']);
    expect(originalRow['revision'], 1);
    expect(await _pendingDrafts(store), isEmpty);
  });

  for (final missingRoute in [false, true]) {
    test('an unsafe active draft is recovered without a fallback PUT (404: $missingRoute)', () async {
      final api = _Api()..cloudOnly = true;
      final store = ConversationProjects('https://hub.test', 'alice', api: api);
      final draft = await store.create('Original name');
      api.upgrade();
      api.beforeWrite = (id) {
        if (id == draft) throw TimeoutException('No acknowledgement');
      };
      await store.read();
      await pumpEventQueue();
      await store.save('New name', id: draft);

      api
        ..beforeWrite = null
        ..guardedRouteAvailable = !missingRoute;
      api.rows.add({
        'id': draft,
        'name': 'Original name',
        'revision': 1,
        'chatIds': <String>[],
        if (!missingRoute) 'nativeMembers': ['private-member'],
      });
      await store.read();
      await pumpEventQueue();
      final rows = await store.read();
      final recovered = rows.singleWhere((row) => row.name == 'New name');
      expect(recovered.id, isNot(draft));
      expect(rows.singleWhere((row) => row.id == draft).name, 'Original name');
      await pumpEventQueue();
      expect(api.guardedWrites, hasLength(1));
      expect(api.legacyWrites.where((write) => write['revision'] == 1), isEmpty);
      expect(api.rows.last['revision'], 1);
      if (!missingRoute) {
        expect(api.rows.last['nativeMembers'], ['private-member']);
      }
      expect((await _pendingDrafts(store)).keys, [recovered.id]);
    });
  }

  test('old Hub refuses a two-project move before any project PUT', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    await store.create('Legacy draft');
    final previousWrites = api.writes.length;
    api
      ..supportsEmpty = true
      ..cloudOnly = false;
    api.rows.add({
      'id': 'project-two',
      'name': 'Two',
      'revision': 1,
      'chatIds': <String>[],
    });
    await expectLater(
      store.moveChat('project-two', 'cloud-task:one', {'account:visible'}),
      throwsA(isA<FormatException>().having(
        (error) => error.message,
        'message',
        contains('更新 Hub'),
      )),
    );
    expect(api.writes, hasLength(previousWrites));
    expect(api.batches, isEmpty);
    expect(api.rows.first['chatIds'], ['member:opaque', 'account:visible']);
    expect(api.rows.last['chatIds'], isEmpty);
  });

  test('moves to an older draft using the revision from its directory read', () async {
    final api = _Api()..cloudOnly = true;
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    final target = await store.create('Legacy draft');
    final previousWrites = api.writes.length;
    api
      ..supportsEmpty = true
      ..cloudOnly = false
      ..directoryRevision = 'before-moving';

    await store.moveChat(target, 'cloud-task:one', {'account:visible'});

    final batch = api.batches.single;
    expect(batch['directoryRevision'], 'before-moving');
    expect((batch['edits'] as List).last['id'], target);
    expect((batch['edits'] as List).last['revision'], 0);
    expect(api.writes, hasLength(previousWrites));
    expect(api.rows.first['chatIds'], ['member:opaque']);
    expect(api.rows.last['chatIds'], ['cloud-task:one']);
    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getString('${store.storageKey}:emptyProjects'), '{}');
  });

  test('a directory conflict during a single-row add makes no fallback writes', () async {
    final api = _Api()
      ..supportsEmpty = true
      ..directoryRevision = 'directory-1';
    api.rows.add({
      'id': 'project-two',
      'name': 'Two',
      'revision': 1,
      'chatIds': <String>[],
    });
    api.beforeBatch = () {
      api.rows.last['chatIds'] = ['cloud-task:one'];
      api.directoryRevision = 'directory-2';
    };
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    await expectLater(
      store.moveChat('project-one', 'cloud-task:one', {}),
      throwsA(isA<ApiFailure>().having((error) => error.status, 'status', 409)),
    );
    expect(api.batches.single['directoryRevision'], 'directory-1');
    expect(api.batches.single['edits'], hasLength(1));
    expect(api.writes, isEmpty);
    expect(api.rows.first['chatIds'], ['member:opaque', 'account:visible']);
    expect(api.rows.last['chatIds'], ['cloud-task:one']);
    final cached = await ConversationProjects('https://hub.test', 'alice').read();
    expect(cached.first.chatIds, ['member:opaque', 'account:visible']);
  });

  test(
    'stale organize selection does not overwrite newer PC membership',
    () async {
      final api = _Api();
      final store = ConversationProjects('https://hub.test', 'alice', api: api);
      final old = (await store.read()).single.chatIds;
      api.rows.single['chatIds'] = [...old, 'task:pc-new'];
      await expectLater(
        store.assign('project-one', [], expectedChatIds: old),
        throwsFormatException,
      );
      expect(api.writes, isEmpty);
      expect(api.rows.single['chatIds'], contains('task:pc-new'));
    },
  );
  test('scope change blocks queued project edits', () async {
    final api = _Api();
    var current = true;
    final store = ConversationProjects(
      'https://hub.test',
      'alice',
      api: api,
      isCurrent: () => current,
    );
    await store.read();
    current = false;
    await expectLater(
      store.moveChat('project-one', 'task:new', {'task:new'}),
      throwsFormatException,
    );
    expect(api.writes, isEmpty);
  });
  test(
    'remote groups preserve unresolved members through rename and assignment',
    () async {
      final api = _Api();
      final store = ConversationProjects('https://hub.test', 'alice', api: api);
      expect((await store.read()).single.chatIds, [
        'member:opaque',
        'account:visible',
      ]);
      await store.save('手机改名', id: 'project-one');
      expect(api.writes.single.containsKey('chatIds'), isFalse);
      await store.assign('project-one', [
        'member:opaque',
        'account:visible',
        'task:new',
      ]);
      expect(api.rows.single['chatIds'], [
        'member:opaque',
        'account:visible',
        'task:new',
      ]);
      await store.remove('project-one');
      expect(api.rows.single['deleted'], isTrue);
      expect(await store.read(), isEmpty);
      expect(
        await ConversationProjects('https://hub.test', 'bob').read(),
        isEmpty,
      );
    },
  );
  test('revision conflict does not replace the last readable cache', () async {
    final api = _Api();
    final store = ConversationProjects('https://hub.test', 'alice', api: api);
    await store.read();
    api.conflict = true;
    await expectLater(
      store.save('未保存', id: 'project-one'),
      throwsA(isA<ApiFailure>()),
    );
    expect(
      (await ConversationProjects(
        'https://hub.test',
        'alice',
      ).read()).single.name,
      'PC项目',
    );
    expect(api.rows.single['name'], 'PC项目');
  });
  test(
    'stale cached members cannot resurrect projects or block creation after reset',
    () async {
      final legacy = ConversationProjects('https://hub.test', 'alice');
      await legacy.save('旧分组');
      final oldId = (await legacy.read()).single.id;
      await legacy.assign(oldId, ['member:obsolete', 'account:removed']);
      final api = _Api()..rows.clear();
      final store = ConversationProjects('https://hub.test', 'alice', api: api);
      expect(await store.read(), isEmpty);
      expect(await store.read(), isEmpty);
      expect(api.writes, isEmpty);
      await store.save('新项目');
      expect(api.writes, hasLength(1));
      expect(api.writes.single['chatIds'], isEmpty);
      expect((await store.read()).single.name, '新项目');
      api.rows.single['deleted'] = true;
      expect(await store.read(), isEmpty);
      expect(api.writes.length, 1);
    },
  );
  test(
    'invalid local cache cannot block an authoritative server read',
    () async {
      final api = _Api();
      final store = ConversationProjects('https://hub.test', 'alice', api: api);
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(store.storageKey, 'invalid old cache');
      expect((await store.read()).single.name, 'PC项目');
      expect(api.writes, isEmpty);
    },
  );
}

Future<Map<String, dynamic>> _pendingDrafts(ConversationProjects store) async {
  final prefs = await SharedPreferences.getInstance();
  return jsonDecode(prefs.getString('${store.storageKey}:emptyProjects') ?? '{}')
      as Map<String, dynamic>;
}

class _Api extends SoduWorkApi {
  static final _projectId = RegExp(r'^project-[\w-]{1,110}$');
  final rows = <Map<String, dynamic>>[
    {
      'id': 'project-one',
      'name': 'PC项目',
      'revision': 2,
      'chatIds': ['member:opaque', 'account:visible'],
    },
  ];
  final writes = <Map<String, dynamic>>[];
  final legacyWrites = <Map<String, dynamic>>[];
  final guardedWrites = <Map<String, dynamic>>[];
  final batches = <Map<String, dynamic>>[];
  String? directoryRevision;
  void Function()? beforeBatch;
  FutureOr<void> Function(int)? beforeRead;
  FutureOr<void> Function(String)? beforeWrite;
  int reads = 0;
  bool conflict = false;
  bool cloudOnly = false;
  bool supportsEmpty = false;
  bool supportsEmptyProjectWriteFence = false;
  bool guardedRouteAvailable = true;
  _Api()
    : super(
        store: DeviceStore(),
        endpoint: const EndpointSettings(
          baseUrl: 'https://hub.test',
          environment: SoduWorkEnvironment.development,
        ),
      );
  void upgrade() {
    supportsEmpty = true;
    supportsEmptyProjectWriteFence = true;
    cloudOnly = false;
  }

  @override
  Future<Map<String, dynamic>> conversationProjects() async {
    reads++;
    await beforeRead?.call(reads);
    return {
      'items': rows.map((r) => Map<String, dynamic>.from(r)..remove('nativeMembers')).toList(),
      if (supportsEmpty) 'supportsEmptyProjects': true,
      if (supportsEmptyProjectWriteFence) 'supportsEmptyProjectWriteFence': true,
      if (directoryRevision != null) 'directoryRevision': directoryRevision,
    };
  }
  @override
  Future<Map<String, dynamic>> saveConversationProjectBatch(
    String revision,
    List<Map<String, dynamic>> edits,
  ) async {
    batches.add({'directoryRevision': revision, 'edits': edits});
    beforeBatch?.call();
    if (directoryRevision != revision) {
      throw const ApiFailure('项目目录已变化，请刷新', status: 409);
    }
    final saved = <Map<String, dynamic>>[];
    for (final edit in edits) {
      _checkProjectId(edit['id'] as String);
      final before = rows.where((row) => row['id'] == edit['id']).firstOrNull;
      expect(edit['revision'], before?['revision'] ?? 0);
      saved.add({
        ...?before,
        ...edit,
        'revision': (edit['revision'] as int) + 1,
      });
    }
    for (final row in saved) {
      final index = rows.indexWhere((old) => old['id'] == row['id']);
      if (index < 0) {
        rows.add(row);
      } else {
        rows[index] = row;
      }
    }
    directoryRevision = 'after-${batches.length}';
    return {'items': saved};
  }
  void _checkProjectId(String id) {
    if (!_projectId.hasMatch(id)) {
      throw const ApiFailure('Invalid project ID', status: 422);
    }
  }

  @override
  Future<Map<String, dynamic>> saveConversationProject(
    String id,
    Map<String, dynamic> data,
  ) {
    legacyWrites.add(Map.from(data));
    return _saveProject(id, data);
  }

  @override
  Future<Map<String, dynamic>> saveEmptyConversationProject(
    String id,
    Map<String, dynamic> data,
  ) async {
    guardedWrites.add({'id': id, ...data});
    if (!guardedRouteAvailable) {
      throw const ApiFailure('Guarded route unavailable', status: 404);
    }
    return _saveProject(id, {
      ...data,
      'keepEmpty': true,
      'chatIds': <String>[],
    }, guarded: true);
  }

  Future<Map<String, dynamic>> _saveProject(
    String id,
    Map<String, dynamic> data, {
    bool guarded = false,
  }) async {
    _checkProjectId(id);
    if (conflict) throw const ApiFailure('项目已在其他设备更新', status: 409);
    writes.add(Map.from(data));
    await beforeWrite?.call(id);
    final index = rows.indexWhere((r) => r['id'] == id);
    if (cloudOnly && index < 0 && (data['chatIds'] as List).isEmpty) {
      throw const ApiFailure('只有包含云端会话的分组才会同步', status: 422);
    }
    final before = index < 0
        ? <String, dynamic>{'chatIds': <String>[]}
        : rows[index];
    if (data['revision'] != (before['revision'] ?? 0)) {
      throw const ApiFailure('项目已在其他设备更新', status: 409);
    }
    if (guarded &&
        ((before['chatIds'] as List?)?.isNotEmpty == true ||
            (before['nativeMembers'] as List?)?.isNotEmpty == true)) {
      throw const ApiFailure('Project changed', status: 409);
    }
    final after = {
      ...before,
      ...data,
      'id': id,
      'revision': (data['revision'] as int) + 1,
      if (cloudOnly && data['chatIds'] is List)
        'deleted': (data['chatIds'] as List).isEmpty,
    };
    if (index < 0) {
      rows.add(after);
    } else {
      rows[index] = after;
    }
    return Map.from(after);
  }
}
