// The legacy allXPaths list contains recorder suggestions only.
Vue.component('xpath-fallbacks', {
    props: {
        owner: Object,
        field: { type: String, default: 'xpath' },
        row: { type: Number, default: -1 }
    },
    data() {
        const zh = document.documentElement.lang.startsWith('zh');
        return { editing: null, labels: zh ? {
            name: '备用 XPath', add: '＋ 添加备用 XPath', remove: '删除', up: '上移', down: '下移',
            primary: '设为主路径', row: '第', suffix: '行', hint: '仅在前一条路径未匹配到元素时，按顺序尝试下一条。'
        } : {
            name: 'Fallback XPaths', add: '+ Add XPath', remove: 'Delete', up: 'Move up', down: 'Move down',
            primary: 'Make primary', row: 'Row ', suffix: '', hint: 'Try the next path only when the previous path matches no elements.'
        }};
    },
    watch: {
        owner() { this.editing = null; },
        primary() { this.editing = null; }
    },
    computed: {
        storage() {
            if (this.row >= 0) return 'pathListFallbackXPaths';
            if (this.field === 'exitElement' || this.field === 'waitElement') return this.field + 'FallbackXPaths';
            return 'fallbackXPaths';
        },
        primary() {
            const value = this.owner[this.field] || '';
            return this.row < 0 ? value : value.split('\n')[this.row];
        },
        paths() {
            if (this.editing) return this.editing;
            const saved = this.owner[this.storage] || [];
            return this.row < 0 ? saved : saved[this.row] || [];
        }
    },
    methods: {
        store(paths) {
            this.editing = paths.some(p => !p.trim()) ? paths : null;
            paths = paths.filter(p => p.trim());
            if (this.row >= 0) {
                const saved = this.owner[this.storage] || [];
                const groups = this.owner.pathList.split('\n').map((_, i) => i === this.row ? paths : saved[i] || []);
                if (groups.some(g => g.length)) this.$set(this.owner, this.storage, groups);
                else this.$delete(this.owner, this.storage);
            } else if (paths.length) this.$set(this.owner, this.storage, paths);
            else this.$delete(this.owner, this.storage);
        },
        update(i, value) {
            const paths = this.paths.slice();
            paths[i] = value;
            this.store(paths);
        },
        add() {
            this.store(this.paths.concat(''));
            this.$nextTick(() => this.$el.querySelectorAll('textarea')[this.paths.length-1].focus());
        },
        move(i, delta) {
            const paths = this.paths.slice();
            paths.splice(i + delta, 0, paths.splice(i, 1)[0]);
            this.store(paths);
        },
        promote(i) {
            const path = this.paths[i].trim();
            if (!path) return;
            const paths = this.paths.slice();
            if (this.primary) paths[i] = this.primary;
            else paths.splice(i, 1);
            this.store(paths);
            if (this.row >= 0) {
                const lines = this.owner.pathList.split('\n');
                lines[this.row] = path;
                this.owner.pathList = lines.join('\n');
            } else {
                this.$set(this.owner, this.field, path);
                this.$emit('primary', path);
            }
        }
    },
    template: `
    <details class="xp-alternatives" v-if="owner">
        <summary><span v-if="row>=0">{{labels.row}}{{row+1}}{{labels.suffix}} · </span>{{labels.name}} <small>{{paths.length}} / 3</small></summary>
        <p>{{labels.hint}}</p>
        <div v-for="(path,i) in paths" :key="i" class="xp-item">
            <textarea class="form-control" rows="2" spellcheck="false" maxlength="12000"
                :aria-label="labels.name+' '+(i+1)" :value="path" @keydown.stop
                @input="update(i,$event.target.value)" @blur="editing=null"></textarea>
            <div><strong>{{i+1}}</strong>
                <button type="button" :disabled="!i" :aria-label="labels.up" @click="move(i,-1)">↑</button>
                <button type="button" :disabled="i===paths.length-1" :aria-label="labels.down" @click="move(i,1)">↓</button>
                <button type="button" :disabled="!path.trim()" @click="promote(i)">{{labels.primary}}</button>
                <button type="button" class="xp-remove" @click="store(paths.filter((_,j)=>i!==j))">{{labels.remove}}</button>
            </div>
        </div>
        <button type="button" v-if="paths.length<3" class="xp-add" @click="add">{{labels.add}}</button>
    </details>`
});
