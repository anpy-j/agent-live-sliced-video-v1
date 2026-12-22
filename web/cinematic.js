/* LiveCut · 星穹灵境设计系统交互补丁
   仅做纯增量增强：让「剪辑版本特性卡」可以点击切换原生 select，
   不接管任何既有事件，所有业务逻辑仍由 app.js 的 change 监听器处理。 */
(function () {
  'use strict';

  var SELECT_IDS = ['directPipelineVersion', 'timelinePipelineVersion'];

  function cardFor(card) {
    return card.matches('[data-pipeline-card][data-sync-select]') ? card : null;
  }

  function sync(select) {
    if (!select || !select.id) return;
    var pressed = String(select.value);
    var cards = document.querySelectorAll('[data-sync-select="' + select.id + '"]');
    for (var i = 0; i < cards.length; i++) {
      cards[i].setAttribute('aria-pressed', String(cards[i].getAttribute('data-pipeline-card') === pressed));
    }
  }

  function syncAll() {
    for (var i = 0; i < SELECT_IDS.length; i++) sync(document.getElementById(SELECT_IDS[i]));
  }

  document.addEventListener('click', function (event) {
    var target = event.target && event.target.closest ? event.target.closest('[data-pipeline-card]') : null;
    var card = target && cardFor(target);
    if (!card) return;
    var select = document.getElementById(card.getAttribute('data-sync-select'));
    if (!select || select.disabled) return;
    event.preventDefault();
    var value = card.getAttribute('data-pipeline-card');
    if (select.value === value) return;
    select.value = value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    sync(select);
  });

  for (var i = 0; i < SELECT_IDS.length; i++) {
    (function (id) {
      var select = document.getElementById(id);
      if (!select) return;
      select.addEventListener('change', function () { sync(select); });
      sync(select);
    })(SELECT_IDS[i]);
  }

  /* 原生 select 也可能被脚本直接改写（打开弹窗、提交后重置、草稿页同步），
     这些路径不会触发 change，因此在弹窗生命周期里补一次同步，保证 aria-pressed 不失真。 */
  var dialog = document.getElementById('newJobDialog');
  if (dialog) {
    ['open', 'close', 'submit'].forEach(function (name) {
      dialog.addEventListener(name, function () { setTimeout(syncAll, 0); });
    });
  }
})();
